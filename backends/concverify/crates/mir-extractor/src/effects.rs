//! Type-directed sync-relevance slicing, HIR safety audit, O1 purity check,
//! and interprocedural effects / O3 must-held lockset propagation.

use crate::points_to::{def_key, DefKey};
use crate::primitives;
use rustc_hir::def::DefKind;
use rustc_hir::def_id::DefId;
use rustc_middle::mir::interpret::{GlobalAlloc, Scalar};
use rustc_middle::mir::*;
use rustc_middle::ty::{self, Ty, TyCtxt};
use rustc_span::Spanned;
use serde_json::Value;
use std::collections::{BTreeMap as Map, BTreeSet as Set, VecDeque};
use sync_ir::ast::{Function, Op};
use sync_ir::sync::{Effects, MirFacts, Purity, SourceSpan, Split};

/// Classification of a non-primitive external call.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SyncRelevance {
    /// Proven pure-data / formatting / hint call in `core`/`alloc`/`std` whose
    /// argument, return, and static-closure types carry zero sync entities.
    BenignStdNoOp { may_panic: bool },
    /// Anything else (custom crates, I/O/process/net/os, sync/thread internals,
    /// callbacks with sync effects or dynamic dispatch, raw pointers).
    Unmodeled,
}

/// HIR visitor recording user-provided `unsafe { ... }` blocks.
pub struct SafetyVisitor(pub Vec<rustc_span::Span>);

impl<'v> rustc_hir::intravisit::Visitor<'v> for SafetyVisitor {
    fn visit_block(&mut self, b: &'v rustc_hir::Block<'v>) {
        if matches!(
            b.rules,
            rustc_hir::BlockCheckMode::UnsafeBlock(rustc_hir::UnsafeSource::UserProvided)
        ) {
            self.0.push(b.span);
        }
        rustc_hir::intravisit::walk_block(self, b);
    }
}

/// Check whether `def_id` contains user `unsafe` blocks or is an `unsafe fn`.
pub fn collect_unsafe_spans<'tcx>(tcx: TyCtxt<'tcx>, def_id: DefId) -> (bool, Vec<rustc_span::Span>) {
    let mut is_unsafe_fn = false;
    if matches!(tcx.def_kind(def_id), DefKind::Fn | DefKind::AssocFn)
        && tcx.fn_sig(def_id).skip_binder().safety().is_unsafe()
    {
        is_unsafe_fn = true;
    }
    let mut spans = Vec::new();
    if let Some(lid) = def_id.as_local()
        && let Some(hir) = tcx.hir_maybe_body_owned_by(lid)
    {
        use rustc_hir::intravisit::Visitor;
        let mut visitor = SafetyVisitor(Vec::new());
        visitor.visit_body(hir);
        spans = visitor.0;
    }
    (is_unsafe_fn || !spans.is_empty(), spans)
}

fn is_sync_adt_path(path: &str, ty_str: &str) -> bool {
    primitives::is_sync_or_guard_ty(ty_str)
        || primitives::is_sync_or_guard_ty(path)
        || path.contains("JoinHandle")
        || path.contains("ScopedJoinHandle")
        || path.contains("PoisonError")
        || path.contains("TryLockError")
        || path.contains("::thread::scoped::Scope")
        || path.ends_with("::thread::Scope")
}

/// Recursively determine whether `ty` transitively owns, references, or wraps
/// any synchronization primitive, guard, join handle, raw pointer, or local
/// type with a non-sync-free custom `Drop` impl.
pub fn ty_contains_sync_entity<'tcx>(tcx: TyCtxt<'tcx>, ty: Ty<'tcx>) -> bool {
    let mut visited = Set::new();
    let mut memo = Map::new();
    let mut visiting = Set::new();
    ty_contains_sync_inner(tcx, ty, &mut visited, &mut memo, &mut visiting)
}

fn ty_contains_sync_inner<'tcx>(
    tcx: TyCtxt<'tcx>,
    ty: Ty<'tcx>,
    visited_adts: &mut Set<DefKey>,
    memo: &mut Map<DefKey, bool>,
    visiting: &mut Set<DefKey>,
) -> bool {
    match ty.kind() {
        ty::Bool | ty::Char | ty::Int(_) | ty::Uint(_) | ty::Float(_) | ty::Str | ty::Never => {
            false
        }
        ty::RawPtr(..) => true,
        ty::Ref(_, inner, _) | ty::Slice(inner) | ty::Array(inner, _) => {
            ty_contains_sync_inner(tcx, *inner, visited_adts, memo, visiting)
        }
        ty::Tuple(elems) => elems
            .iter()
            .any(|e| ty_contains_sync_inner(tcx, e, visited_adts, memo, visiting)),
        ty::Adt(adt, args) => {
            let did = adt.did();
            let path = tcx.def_path_str(did);
            let ty_str = ty.to_string();
            if is_sync_adt_path(&path, &ty_str) {
                return true;
            }
            let krate = tcx.crate_name(did.krate);
            let is_std_krate = matches!(krate.as_str(), "core" | "alloc" | "std");
            // Interior mutability cells stay fail-closed when wrapping arbitrary data.
            if path.contains("::cell::UnsafeCell")
                || path.contains("::cell::RefCell")
                || path.contains("::cell::Cell")
                || path.contains("::cell::OnceCell")
            {
                return true;
            }
            // Local custom `Drop` impls must be proven transitively sync-free.
            if let Some(dtor) = adt.destructor(tcx)
                && dtor.did.is_local()
                && !def_is_transitively_sync_free(tcx, dtor.did, memo, visiting)
            {
                return true;
            }
            // Check generic type arguments first (catches Vec<Mutex<T>>, Option<Guard>, HashMap<K, Arc<Mutex<T>>>).
            if args
                .types()
                .any(|t| ty_contains_sync_inner(tcx, t, visited_adts, memo, visiting))
            {
                return true;
            }
            let dkey = def_key(did);
            if !visited_adts.insert(dkey) {
                return false;
            }
            let inspect_fields = !is_std_krate
                || matches!(
                    tcx.item_name(did).as_str(),
                    "Option"
                        | "Result"
                        | "Vec"
                        | "Box"
                        | "Arc"
                        | "Rc"
                        | "VecDeque"
                        | "HashMap"
                        | "BTreeMap"
                        | "HashSet"
                        | "BTreeSet"
                        | "ControlFlow"
                );
            let found = if inspect_fields {
                adt.all_fields().any(|f| {
                    let fty = f.ty(tcx, *args).skip_normalization();
                    ty_contains_sync_inner(tcx, fty, visited_adts, memo, visiting)
                })
            } else {
                false
            };
            visited_adts.remove(&dkey);
            found
        }
        ty::Closure(_, args) => args
            .as_closure()
            .upvar_tys()
            .iter()
            .any(|t| ty_contains_sync_inner(tcx, t, visited_adts, memo, visiting)),
        ty::Coroutine(_, args) => args
            .as_coroutine()
            .upvar_tys()
            .iter()
            .any(|t| ty_contains_sync_inner(tcx, t, visited_adts, memo, visiting)),
        ty::Dynamic(..) => {
            let s = ty.to_string();
            // `Result<T, Box<dyn Any + Send>>` is standard JoinHandle return payload.
            !s.contains("Any")
        }
        _ => false,
    }
}

/// True if `ty` contains any callable (`Closure`, `FnDef`, `FnPtr`, `Coroutine`, `Dynamic`).
pub fn ty_contains_callable<'tcx>(ty: Ty<'tcx>) -> bool {
    for arg in ty.walk() {
        if let Some(sub) = arg.as_type() {
            match sub.kind() {
                ty::Closure(..)
                | ty::Coroutine(..)
                | ty::CoroutineClosure(..)
                | ty::FnDef(..)
                | ty::FnPtr(..) => return true,
                ty::Dynamic(..) => {
                    if !sub.to_string().contains("Any") {
                        return true;
                    }
                }
                _ => {}
            }
        }
    }
    false
}

/// Collect static callable `DefId`s inside `ty`; returns `None` if an opaque
/// dynamic callable (`FnPtr`, `dyn Fn`) is present.
fn collect_static_callables<'tcx>(ty: Ty<'tcx>) -> Option<Vec<DefId>> {
    let mut out = Vec::new();
    for arg in ty.walk() {
        if let Some(sub) = arg.as_type() {
            match sub.kind() {
                ty::Closure(cid, _) | ty::FnDef(cid, _) => out.push(*cid),
                ty::Coroutine(..) | ty::CoroutineClosure(..) | ty::FnPtr(..) => return None,
                ty::Dynamic(..) if !sub.to_string().contains("Any") => return None,
                _ => {}
            }
        }
    }
    Some(out)
}

fn is_forbidden_std_path(path: &str) -> bool {
    const FORBIDDEN: &[&str] = &[
        "::sync::",
        "::thread::",
        "std::process::",
        "std::fs::",
        "std::net::",
        "std::os::",
        "std::ffi::",
        "core::arch::",
        "std::arch::",
    ];
    FORBIDDEN.iter().any(|p| path.contains(p))
}

fn is_panic_or_bounds_path(path: &str) -> bool {
    path.contains("panicking")
        || path.contains("begin_panic")
        || path.ends_with("::unwrap")
        || path.ends_with("::expect")
        || path.ends_with("::index")
        || path.ends_with("::index_mut")
}

/// Transitively prove that a local function/closure/drop impl performs NO
/// synchronization, calls NO unsafe code, references NO sync statics, and
/// invokes only sync-free local helpers or benign pure stdlib calls.
pub fn def_is_transitively_sync_free<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    memo: &mut Map<DefKey, bool>,
    visiting: &mut Set<DefKey>,
) -> bool {
    let dk = crate::points_to::def_key(def_id);
    if let Some(&cached) = memo.get(&dk) {
        return cached;
    }
    if !def_id.is_local() || !tcx.is_mir_available(def_id) {
        return false;
    }
    if !visiting.insert(dk) {
        // Recursive cycles fail closed.
        return false;
    }
    let ok = (|| {
        let (has_unsafe, _) = collect_unsafe_spans(tcx, def_id);
        if has_unsafe {
            return false;
        }
        let body = tcx.optimized_mir(def_id);
        for decl in body.local_decls.iter() {
            if ty_contains_sync_entity(tcx, decl.ty) {
                return false;
            }
        }
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && let Rvalue::Use(Operand::Constant(c), _) = &pair.1
                    && let Some(Scalar::Ptr(ptr, _)) = c.const_.try_to_scalar()
                    && let GlobalAlloc::Static(sid) = tcx.global_alloc(ptr.provenance.alloc_id())
                {
                    let sty = tcx.type_of(sid).instantiate_identity().skip_normalization();
                    if ty_contains_sync_entity(tcx, sty) {
                        return false;
                    }
                }
            }
            if let TerminatorKind::Call {
                func,
                args,
                destination,
                ..
            } = &bb.terminator().kind
            {
                let Some((callee, _)) = func.const_fn_def() else {
                    return false;
                };
                let cpath = tcx.def_path_str(callee);
                if primitives::classify_path(&cpath).is_some_and(|op| {
                    !matches!(
                        op,
                        primitives::PrimitiveOp::PureDiscriminant
                            | primitives::PrimitiveOp::CheckedArith
                            | primitives::PrimitiveOp::Thread {
                                method: primitives::ThreadMethod::YieldHint
                            }
                            | primitives::PrimitiveOp::Container(_)
                            | primitives::PrimitiveOp::TransparentWrapper
                    )
                }) {
                    return false;
                }
                if callee.is_local() {
                    if !def_is_transitively_sync_free(tcx, callee, memo, visiting) {
                        return false;
                    }
                } else {
                    let rel = classify_external_call_inner(
                        tcx,
                        callee,
                        &cpath,
                        body,
                        args,
                        *destination,
                        memo,
                        visiting,
                    );
                    if !matches!(rel, SyncRelevance::BenignStdNoOp { .. }) {
                        return false;
                    }
                }
            }
        }
        true
    })();
    visiting.remove(&dk);
    memo.insert(dk, ok);
    ok
}

/// Type-directed sync-relevance classifier for external calls not matched by
/// `primitives::classify_path`.
pub fn classify_external_call<'tcx>(
    tcx: TyCtxt<'tcx>,
    callee: DefId,
    callee_path: &str,
    body: &Body<'tcx>,
    args: &[Spanned<Operand<'tcx>>],
    destination: Place<'tcx>,
) -> SyncRelevance {
    let mut memo = Map::new();
    let mut visiting = Set::new();
    classify_external_call_inner(
        tcx,
        callee,
        callee_path,
        body,
        args,
        destination,
        &mut memo,
        &mut visiting,
    )
}

#[allow(clippy::too_many_arguments)]
fn classify_external_call_inner<'tcx>(
    tcx: TyCtxt<'tcx>,
    callee: DefId,
    callee_path: &str,
    body: &Body<'tcx>,
    args: &[Spanned<Operand<'tcx>>],
    destination: Place<'tcx>,
    memo: &mut Map<DefKey, bool>,
    visiting: &mut Set<DefKey>,
) -> SyncRelevance {
    let krate = tcx.crate_name(callee.krate);
    if !matches!(krate.as_str(), "core" | "alloc" | "std") {
        return SyncRelevance::Unmodeled;
    }
    let norm = primitives::normalize_def_path(callee_path.trim());
    // Explicit formatting/logging/panic/hint fast-path — still rejects any sync-carrying argument
    // so a custom `Display::fmt` hiding a `Mutex` lock cannot bypass analysis.
    if primitives::is_benign_fmt_or_hint_path(callee_path) {
        let mut visited = Set::new();
        let any_sync_arg = args.iter().any(|a| {
            ty_contains_sync_entity_with_memo(
                tcx,
                a.node.ty(body, tcx),
                &mut visited,
                memo,
                visiting,
            )
        });
        if any_sync_arg {
            return SyncRelevance::Unmodeled;
        }
        return SyncRelevance::BenignStdNoOp {
            may_panic: is_panic_or_bounds_path(&norm),
        };
    }

    if is_forbidden_std_path(&norm) {
        return SyncRelevance::Unmodeled;
    }
    let dst_ty = body.local_decls[destination.local].ty;
    let mut visited = Set::new();
    if ty_contains_sync_entity_with_memo(tcx, dst_ty, &mut visited, memo, visiting) {
        return SyncRelevance::Unmodeled;
    }
    for a in args {
        let aty = a.node.ty(body, tcx);
        if ty_contains_sync_entity_with_memo(tcx, aty, &mut visited, memo, visiting) {
            return SyncRelevance::Unmodeled;
        }
        if ty_contains_callable(aty) {
            let Some(callables) = collect_static_callables(aty) else {
                return SyncRelevance::Unmodeled;
            };
            for cid in callables {
                if !def_is_transitively_sync_free(tcx, cid, memo, visiting) {
                    return SyncRelevance::Unmodeled;
                }
            }
        }
    }
    SyncRelevance::BenignStdNoOp {
        may_panic: is_panic_or_bounds_path(&norm),
    }
}

fn ty_contains_sync_entity_with_memo<'tcx>(
    tcx: TyCtxt<'tcx>,
    ty: Ty<'tcx>,
    visited_adts: &mut Set<DefKey>,
    memo: &mut Map<DefKey, bool>,
    visiting: &mut Set<DefKey>,
) -> bool {
    ty_contains_sync_inner(tcx, ty, visited_adts, memo, visiting)
}

type SpanKey = (String, u32, u32, u32, u32);

fn span_to_key(s: &SourceSpan) -> SpanKey {
    (s.file.clone(), s.line, s.col, s.end_line, s.end_col)
}

fn key_to_span(k: &SpanKey) -> SourceSpan {
    SourceSpan {
        file: k.0.clone(),
        line: k.1,
        col: k.2,
        end_line: k.3,
        end_col: k.4,
    }
}

/// Solve forward must-held (intersection) and may-held (union) locksets on MIR CFG.
pub fn solve_cfg_locksets<'tcx>(
    body: &Body<'tcx>,
    changes: &Map<BasicBlock, Vec<(String, bool)>>,
) -> (Map<BasicBlock, Set<String>>, Map<BasicBlock, Set<String>>) {
    let mut ins = Map::from([(START_BLOCK, Set::<String>::new())]);
    let mut may_ins = Map::from([(START_BLOCK, Set::<String>::new())]);
    let mut q = VecDeque::from([START_BLOCK]);
    while let Some(b) = q.pop_front() {
        let (mut must_s, mut may_s) = (ins[&b].clone(), may_ins[&b].clone());
        for (r, acq) in changes.get(&b).into_iter().flatten() {
            if *acq {
                must_s.insert(r.clone());
                may_s.insert(r.clone());
            } else {
                must_s.remove(r);
                may_s.remove(r);
            }
        }
        for succ in body.basic_blocks[b].terminator().successors() {
            if body.basic_blocks[succ].is_cleanup {
                continue;
            }
            let meet = ins.get(&succ).map_or_else(
                || must_s.clone(),
                |o| o.intersection(&must_s).cloned().collect(),
            );
            let join = may_ins.get(&succ).map_or_else(
                || may_s.clone(),
                |o| o.union(&may_s).cloned().collect(),
            );
            if ins.get(&succ) != Some(&meet) || may_ins.get(&succ) != Some(&join) {
                ins.insert(succ, meet);
                may_ins.insert(succ, join);
                q.push_back(succ);
            }
        }
    }
    (ins, may_ins)
}

/// Track `read -> drop -> reacquire -> dependent write` TOCTOU lock splits along real CFG paths.
///
/// Propagates both lock-lifecycle `Phase`s and controlling branch-decision resources
/// forward along CFG edges so sibling branches never cross-contaminate while
/// `if x > 0 { *m.lock().unwrap() -= 1; }` is strictly detected.
pub fn find_toctou_splits<'tcx>(
    body: &Body<'tcx>,
    fn_name: &str,
    reads: &Map<BasicBlock, Vec<(String, String, SourceSpan)>>,
    drops: &Map<BasicBlock, Vec<(String, SourceSpan)>>,
    acqs: &Map<BasicBlock, Vec<(String, SourceSpan)>>,
    writes: &Map<BasicBlock, Vec<(String, SourceSpan, Set<String>)>>,
    decisions: &Map<BasicBlock, Set<String>>,
) -> Vec<Split> {
    #[derive(Clone, PartialEq, Eq, PartialOrd, Ord)]
    enum Phase {
        Read(String, SpanKey),
        Dropped(String, SpanKey, SpanKey),
        Reacq(String, SpanKey, SpanKey, SpanKey),
    }
    let mut states = Map::<BasicBlock, (Set<Phase>, Set<String>)>::new();
    let mut q = VecDeque::from([START_BLOCK]);
    states.insert(START_BLOCK, (Set::new(), Set::new()));
    let mut splits = Vec::new();
    let mut seen_splits = Set::<(String, u32, u32, u32)>::new();
    while let Some(bid) = q.pop_front() {
        let (mut cur, mut dec) = states[&bid].clone();
        for (r, v, rs) in reads.get(&bid).into_iter().flatten() {
            cur.insert(Phase::Read(format!("{r}\0{v}"), span_to_key(rs)));
        }
        for (r, ds) in drops.get(&bid).into_iter().flatten() {
            let dk = span_to_key(ds);
            let pfx = format!("{r}\0");
            let next: Set<Phase> = cur
                .iter()
                .filter_map(|p| match p {
                    Phase::Read(rv, rs) if rv.starts_with(&pfx) => {
                        Some(Phase::Dropped(rv.clone(), rs.clone(), dk.clone()))
                    }
                    _ => None,
                })
                .collect();
            cur.extend(next);
        }
        for (r, acq_sp) in acqs.get(&bid).into_iter().flatten() {
            let ak = span_to_key(acq_sp);
            let pfx = format!("{r}\0");
            let next: Set<Phase> = cur
                .iter()
                .filter_map(|p| match p {
                    Phase::Dropped(rv, rs, ds) if rv.starts_with(&pfx) => {
                        Some(Phase::Reacq(rv.clone(), rs.clone(), ds.clone(), ak.clone()))
                    }
                    _ => None,
                })
                .collect();
            cur.extend(next);
        }
        if let Some(d_here) = decisions.get(&bid) {
            dec.extend(d_here.iter().cloned());
        }
        for (r, ws, carried) in writes.get(&bid).into_iter().flatten() {
            let dep = carried.contains(r) || dec.contains(r);
            let pfx = format!("{r}\0");
            for p in &cur {
                if dep
                    && let Phase::Reacq(rv, rs, ds, acq_k) = p
                    && let Some((_, var)) = rv.split_once('\0')
                    && rv.starts_with(&pfx)
                    && seen_splits.insert((r.clone(), rs.1, ds.1, ws.line))
                {
                    splits.push(Split {
                        fn_name: fn_name.into(),
                        resource: r.clone(),
                        read_span: key_to_span(rs),
                        drop_span: key_to_span(ds),
                        reacquire_span: key_to_span(acq_k),
                        write_span: ws.clone(),
                        carried_var: var.into(),
                    });
                }
            }
        }
        for succ in body.basic_blocks[bid].terminator().successors() {
            if body.basic_blocks[succ].is_cleanup {
                continue;
            }
            let is_new = !states.contains_key(&succ);
            let entry = states.entry(succ).or_default();
            let before = (entry.0.len(), entry.1.len());
            entry.0.extend(cur.iter().cloned());
            entry.1.extend(dec.iter().cloned());
            if is_new || (entry.0.len(), entry.1.len()) != before {
                q.push_back(succ);
            }
        }
    }
    splits
}

/// Extract blocking-guard-across-await suspensions from coroutine MIR layouts.
pub fn collect_lock_across_await<'tcx>(
    tcx: TyCtxt<'tcx>,
    body: &Body<'tcx>,
    fn_name: &str,
) -> Vec<sync_ir::sync::Suspension> {
    let mut out = Vec::new();
    if let Some(layout) = body
        .coroutine
        .as_ref()
        .and_then(|c| c.coroutine_layout.as_ref())
    {
        for (variant, fields) in layout.variant_fields.iter_enumerated().skip(3) {
            for saved in fields {
                let ty = layout.field_tys[*saved].ty.to_string();
                if primitives::is_blocking_guard_across_await(&ty) {
                    out.push(sync_ir::sync::Suspension {
                        fn_name: fn_name.to_string(),
                        yield_span: crate::span(tcx, layout.variant_source_info[variant].span),
                        held_guard_type: ty,
                        resource: format!("saved{}", saved.as_usize()),
                    });
                }
            }
        }
    }
    out
}

/// Compute a field path suffix for a MIR `Place` (e.g. `a` or `inner_count`).
pub fn place_field_name<'tcx>(body: &Body<'tcx>, p: Place<'tcx>) -> Option<String> {
    let mut ty = body.local_decls[p.local].ty;
    let mut path = vec![];
    for elem in p.projection.iter() {
        match elem {
            ProjectionElem::Deref => ty = ty.builtin_deref(true)?,
            ProjectionElem::Field(i, t) => {
                if let Some(adt) = ty.ty_adt_def()
                    && adt.is_struct()
                {
                    path.push(adt.non_enum_variant().fields.get(i)?.name.to_string());
                } else if matches!(ty.kind(), ty::Tuple(_)) {
                    path.push(i.as_usize().to_string());
                }
                ty = t;
            }
            _ => return None,
        }
    }
    (!path.is_empty()).then(|| path.join("_"))
}

/// True when `Call` is a pure lock poison-recovery call (`unwrap_or_else(|e| e.into_inner())`).
pub fn is_poison_recover_call<'tcx>(
    tcx: TyCtxt<'tcx>,
    path: &str,
    args: &[Spanned<Operand<'tcx>>],
    body: &Body<'tcx>,
    dst_local: Local,
) -> bool {
    if !path.ends_with("::unwrap_or_else")
        || (!path.contains("Result") && !path.contains("result::"))
    {
        return false;
    }
    if primitives::classify_guard_type(&body.local_decls[dst_local].ty.to_string()).is_none() {
        return false;
    }
    let Some(cb_arg) = args.get(1) else {
        return false;
    };
    match cb_arg.node.ty(body, tcx).kind() {
        ty::FnDef(def_id, _) => {
            let p = tcx.def_path_str(*def_id);
            p.contains("PoisonError") && p.ends_with("::into_inner")
        }
        ty::Closure(def_id, _) => {
            if collect_unsafe_spans(tcx, *def_id).0 {
                return false;
            }
            let mut saw = false;
            for bb in tcx
                .optimized_mir(*def_id)
                .basic_blocks
                .iter()
                .filter(|b| !b.is_cleanup)
            {
                if let TerminatorKind::Call { func, .. } = &bb.terminator().kind {
                    let Some((c, _)) = func.const_fn_def() else {
                        return false;
                    };
                    let cp = tcx.def_path_str(c);
                    if cp.contains("PoisonError") && cp.ends_with("::into_inner") {
                        saw = true;
                    } else {
                        return false;
                    }
                }
            }
            saw
        }
        _ => false,
    }
}

/// Pre-scan conditional `Ok`/`Some`/`Continue` guard downcasts and `Err` `PoisonError` downcasts.
pub fn collect_lock_downcasts<'tcx>(
    body: &Body<'tcx>,
) -> (Map<Local, Local>, Map<Local, Local>) {
    let mut conditional = Map::new();
    let mut poison_from_lock = Map::new();
    for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
        for stmt in &bb.statements {
            if let StatementKind::Assign(pair) = &stmt.kind
                && let Rvalue::Use(op, _) = &pair.1
                && let Some(src) = crate::const_eval::operand(op)
                && src
                    .projection
                    .iter()
                    .any(|p| matches!(p, ProjectionElem::Downcast(..)))
            {
                let dty = body.local_decls[pair.0.local].ty.to_string();
                if primitives::classify_guard_type(&dty).is_some() {
                    conditional.insert(src.local, pair.0.local);
                } else if dty.contains("PoisonError") {
                    poison_from_lock.insert(pair.0.local, src.local);
                }
            }
        }
    }
    (conditional, poison_from_lock)
}

/// Returns `true` if `callee_path` is a benign non-sync call allowed to be
/// skipped inside critical section extraction when no `&mut` guard ref is passed.
pub fn is_section_benign_call<'tcx>(
    tcx: TyCtxt<'tcx>,
    callee: DefId,
    callee_path: &str,
    body: &Body<'tcx>,
    args: &[Spanned<Operand<'tcx>>],
    destination: Place<'tcx>,
) -> bool {
    if primitives::is_benign_fmt_or_hint_path(callee_path) {
        return matches!(
            classify_external_call(tcx, callee, callee_path, body, args, destination),
            SyncRelevance::BenignStdNoOp { .. }
        );
    }
    false
}

/// True if any non-cleanup `Return` block may still hold an unreleased lock guard.
pub fn has_unresolved_return_guard(
    body: &Body<'_>,
    may_ins: &Map<BasicBlock, Set<String>>,
    changes: &Map<BasicBlock, Vec<(String, bool)>>,
) -> bool {
    body.basic_blocks
        .iter_enumerated()
        .filter(|(_, b)| !b.is_cleanup && matches!(b.terminator().kind, TerminatorKind::Return))
        .any(|(bid, _)| {
            let mut m = may_ins.get(&bid).cloned().unwrap_or_default();
            for (r, acq) in changes.get(&bid).into_iter().flatten() {
                if *acq {
                    m.insert(r.clone());
                } else {
                    m.remove(r);
                }
            }
            !m.is_empty()
        })
}

/// Check O1 hole purity and anchor protocol steps against `codegen.json`.
pub fn check_codegen_map_purity(
    map: &Value,
    facts: &mut MirFacts,
    functions: &[Function],
    locations: &Map<String, SourceSpan>,
    calls: &Map<String, Vec<(String, SourceSpan)>>,
    purity_calls: &Map<String, Vec<(String, SourceSpan)>>,
    sync_sites: &[(String, String, SourceSpan)],
    unsafe_sites: &[(String, SourceSpan)],
) {
    for hole in map["fn_holes"].as_array().into_iter().flatten() {
        let Some(steps) = hole["protocol_steps"].as_array() else {
            continue;
        };
        if steps.is_empty() {
            continue;
        }
        let file = hole["file"].as_str().unwrap_or("").replace('\\', "/");
        let line = hole["start_line"].as_u64().unwrap_or(0) as u32;
        let end_line = hole["end_line"].as_u64().unwrap_or(0) as u32;
        let observed = sync_sites
            .iter()
            .filter(|(_, _, pos)| {
                pos.file.replace('\\', "/").ends_with(&file) && (line..=end_line).contains(&pos.line)
            })
            .count();
        if observed == 0
            && steps
                .iter()
                .any(|v| v.as_str().is_some_and(|v| !v.contains("seq_hole(")))
        {
            let hole_id = hole["id"].as_str().unwrap_or("unknown");
            facts
                .soundness_boundary
                .unmodeled_ops
                .push(sync_ir::sync::UnmodeledOp {
                    reason: format!("unresolved_anchor_protocol:{hole_id}"),
                    span: Some(SourceSpan {
                        file,
                        line,
                        col: 1,
                        end_line,
                        end_col: 1,
                    }),
                });
        }
    }

    for key in ["hole_ranges", "type_hole_ranges", "fn_hole_ranges"] {
        for (id, range) in map[key].as_object().into_iter().flatten() {
            let inside = |p: &SourceSpan| {
                let file = range["file"].as_str().unwrap_or("").replace('\\', "/");
                p.file.replace('\\', "/").ends_with(&file)
                    && (range["start_line"].as_u64().unwrap_or(1)
                        ..=range["end_line"].as_u64().unwrap_or(0))
                        .contains(&(p.line as u64))
            };
            let protocol = key == "fn_hole_ranges";
            let declared = range
                .get("protocol_steps")
                .or_else(|| {
                    map["fn_holes"]
                        .as_array()?
                        .iter()
                        .find(|hole| hole["id"] == id.as_str())?
                        .get("protocol_steps")
                })
                .and_then(Value::as_array);
            let mut queue = VecDeque::new();
            for (caller, site) in unsafe_sites {
                if inside(site) {
                    queue.push_back((vec![caller.clone()], site.clone()));
                }
            }
            if protocol
                && let Some(steps) = declared
            {
                for f in functions {
                    let caller = &f.name;
                    for st in &f.body {
                        let (kind, resource) = match &st.op {
                            Op::MutexLock { resource } => ("mutex_lock", resource.as_str()),
                            Op::MutexUnlock { resource } => ("mutex_unlock", resource.as_str()),
                            Op::RwLockRead { resource } => ("rwlock_read", resource.as_str()),
                            Op::RwLockWrite { resource } => ("rwlock_write", resource.as_str()),
                            Op::RwLockUnlock { resource } => ("rwlock_unlock", resource.as_str()),
                            Op::SemaphoreAcquire { resource, .. } => {
                                ("semaphore_acquire", resource.as_str())
                            }
                            Op::SemaphoreRelease { resource, .. } => {
                                ("semaphore_release", resource.as_str())
                            }
                            Op::BarrierWait { resource } => ("barrier_wait", resource.as_str()),
                            Op::AtomicLoad { resource, .. } => ("atomic_load", resource.as_str()),
                            Op::AtomicStore { resource, .. } => ("atomic_store", resource.as_str()),
                            Op::AtomicCas { resource, .. } => ("atomic_cas", resource.as_str()),
                            Op::ChannelSend { channel, .. } => ("channel_send", channel.as_str()),
                            Op::ChannelRecv { channel, .. } => ("channel_recv", channel.as_str()),
                            Op::CondvarWait { condvar, .. } => ("condvar_wait", condvar.as_str()),
                            Op::CondvarNotify { condvar } => ("condvar_notify", condvar.as_str()),
                            Op::CondvarNotifyAll { condvar } => {
                                ("condvar_notify_all", condvar.as_str())
                            }
                            _ => continue,
                        };
                        let Some(site) = locations.get(&format!("main::{caller}::{}", st.sid))
                        else {
                            continue;
                        };
                        if !inside(site) {
                            continue;
                        }
                        let field = resource.strip_prefix("lock_").unwrap_or(resource);
                        let mapped = map["resources"]
                            .as_array()
                            .and_then(|rows| rows.iter().find(|r| r["field"] == field))
                            .and_then(|r| r["fqn"].as_str())
                            .unwrap_or(field);
                        let allowed = steps.iter().filter_map(Value::as_str).any(|step| {
                            let text = step.split_once(": ").map_or(step, |(_, v)| v);
                            let Some((action, args)) = text.split_once('(') else {
                                return text == kind;
                            };
                            let arg = args.split([',', ')']).next().unwrap_or("");
                            action == kind
                                && (arg == mapped || arg.rsplit("::").next() == Some(field))
                        });
                        if !allowed {
                            facts.o1_purity.push(Purity {
                                hole_id: id.clone(),
                                pure: false,
                                span: site.clone(),
                                chain: vec![caller.to_string(), format!("{kind}({mapped})")],
                            });
                        }
                    }
                }
            }

            for (caller, edges) in purity_calls {
                for (callee, site) in edges {
                    if inside(site) {
                        queue.push_back((vec![caller.clone(), callee.clone()], site.clone()));
                    }
                }
            }
            for (caller, _, site) in sync_sites {
                if inside(site) {
                    queue.push_back((vec![caller.clone()], site.clone()));
                }
            }
            let mut seen = Set::new();
            while let Some((mut chain, site)) = queue.pop_front() {
                let last = chain.last().unwrap().clone();
                if !seen.insert(last.clone()) {
                    continue;
                }
                if let Some(e) = facts.effects.get(&last)
                    && ((e.has_unsafe
                        && (chain.len() > 1
                            || unsafe_sites.iter().any(|(f, p)| f == &last && inside(p))))
                        || (!protocol && !e.sync_effects.is_empty()))
                {
                    if let Some(op) = e.sync_effects.first() {
                        chain.push(op.clone());
                    }
                    facts.o1_purity.push(Purity {
                        hole_id: id.clone(),
                        pure: false,
                        chain,
                        span: site,
                    });
                    break;
                }
                for (callee, _) in calls.get(&last).into_iter().flatten() {
                    let mut next = chain.clone();
                    next.push(callee.clone());
                    queue.push_back((next, site.clone()));
                }
            }
        }
    }
}

/// Propagate interprocedural must-held locksets for O3 data guards and
/// transitive `Effects` summaries across local call edges.
pub fn propagate_interprocedural_facts(
    facts: &mut MirFacts,
    calls: &Map<String, Vec<(String, SourceSpan)>>,
    call_held_edges: Vec<(String, String, Set<String>)>,
    all_o3_sites: Vec<(String, rustc_middle::mir::BasicBlock, usize)>,
    inst_ins: &Map<String, Map<rustc_middle::mir::BasicBlock, Set<String>>>,
) {
    let mut callers_of = Map::<String, Vec<(String, Set<String>)>>::new();
    for (caller, callee, local_held) in call_held_edges {
        callers_of
            .entry(callee)
            .or_default()
            .push((caller, local_held));
    }
    let mut entry_held = Map::<String, Set<String>>::new();
    for _ in 0..(facts.effects.len() + 2) {
        let mut changed = false;
        for (callee, edges) in &callers_of {
            let mut meet: Option<Set<String>> = None;
            for (caller, local_held) in edges {
                if caller == callee {
                    continue;
                }
                let mut site_held = entry_held.get(caller).cloned().unwrap_or_default();
                site_held.extend(local_held.iter().cloned());
                meet = Some(match meet {
                    None => site_held,
                    Some(prev) => prev.intersection(&site_held).cloned().collect(),
                });
            }
            if let Some(m) = meet
                && entry_held.get(callee) != Some(&m)
            {
                entry_held.insert(callee.clone(), m);
                changed = true;
            }
        }
        if !changed {
            break;
        }
    }
    for (fn_name, bid, index) in all_o3_sites {
        let mut held_set = entry_held.get(&fn_name).cloned().unwrap_or_default();
        if let Some(local_set) = inst_ins.get(&fn_name).and_then(|m| m.get(&bid)) {
            held_set.extend(local_set.iter().cloned());
        }
        facts.o3_data_guards[index].definitely_held_locks = held_set;
    }

    for _ in 0..facts.effects.len() {
        let prev = facts.effects.clone();
        for (caller, edges) in calls {
            let Some(f) = facts.effects.get_mut(caller) else {
                continue;
            };
            for (callee, _) in edges {
                if let Some(e) = prev.get(callee) {
                    f.sync_effects.extend(e.sync_effects.clone());
                    f.shared_reads.extend(e.shared_reads.clone());
                    f.shared_writes.extend(e.shared_writes.clone());
                    f.may_panic |= e.may_panic;
                    f.has_unsafe |= e.has_unsafe;
                } else {
                    facts.soundness_boundary.color_complete = false;
                }
            }
        }
    }
}

#[allow(dead_code)]
pub fn default_effects() -> Effects {
    Effects::default()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn forbidden_std_paths_catch_sync_thread_and_os() {
        assert!(is_forbidden_std_path("std::sync::Mutex::lock"));
        assert!(is_forbidden_std_path("std::thread::park"));
        assert!(is_forbidden_std_path("std::fs::read"));
        assert!(is_forbidden_std_path("std::net::TcpStream::connect"));
        assert!(!is_forbidden_std_path("alloc::vec::Vec::push"));
        assert!(!is_forbidden_std_path("core::fmt::Arguments::from_str"));
    }

    #[test]
    fn panic_path_detection() {
        assert!(is_panic_or_bounds_path("core::panicking::assert_failed"));
        assert!(is_panic_or_bounds_path("std::rt::begin_panic"));
        assert!(is_panic_or_bounds_path("core::option::Option::unwrap"));
        assert!(!is_panic_or_bounds_path("core::option::Option::is_none"));
    }
}
