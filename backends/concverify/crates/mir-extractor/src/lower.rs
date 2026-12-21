//! Top-level `mir-extractor v3` pipeline orchestrator.
//!
//! Coordinates dual entry discovery, field-sensitive points-to & `LockClass`
//! analysis, bounded loop/handle-bag unrolling, CFG lockset/TOCTOU dataflow,
//! strongly-typed SyncIR lowering, critical-section SMT extraction, and
//! interprocedural O1/O3/Effects propagation.

use super::*;
use crate::api_entry::EntryConfig;
use crate::const_eval::{self, operand};
use crate::containers::{self, BoundedLoop, HandleBag, LoopKind};
use crate::effects::{self, SyncRelevance};
use crate::points_to::{self, ResRef};
use crate::primitives::{
    self, AtomicMethod, CondvarMethod, LockKind, LockMethod, PrimitiveOp, ThreadMethod,
};
use crate::protocol_lower::{self, FnBuilder};
use rustc_middle::mir::interpret::{GlobalAlloc, Scalar};
use rustc_middle::ty;
use serde_json::Value;
use std::collections::{BTreeMap as Map, BTreeSet as Set, VecDeque};
use sync_ir::ast::{Function, Op};
use sync_ir::sync::*;

pub(crate) fn role(s: &str) -> String {
    if let Some(worker) = s.strip_prefix("main::cf_")
        && worker != "main"
        && !worker.contains("::")
    {
        return sanitize_name(worker);
    }
    sanitize_name(s)
}

pub(crate) fn sanitize_name(s: &str) -> String {
    s.chars()
        .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
        .collect()
}

fn record_acquire(
    st: &mut FnState,
    cur_held: &mut Map<String, SourceSpan>,
    bid: BasicBlock,
    dst: Local,
    lk: LockKind,
    lm: LockMethod,
    r: String,
    pos: &SourceSpan,
    fb: &mut FnBuilder,
    cur_lbl: &str,
    line: &mut usize,
) {
    cur_held.insert(r.clone(), pos.clone());
    st.changes.entry(bid).or_default().push((r.clone(), true));
    st.bb_acqs.entry(bid).or_default().push((r.clone(), pos.clone()));
    st.aliases.insert(dst, r.clone());
    fb.emit_at(cur_lbl, line, protocol_lower::lock_op(lk, lm, r), pos, None);
}

#[derive(Default)]
struct LowerCtx {
    sections: Vec<CriticalSectionIr>,
    all_o3_sites: Vec<(String, BasicBlock, usize)>,
    inst_ins: Map<String, Map<BasicBlock, Set<String>>>,
    call_held_edges: Vec<(String, String, Set<String>)>,
    initializations: Vec<InitState>,
    seen_inits: Set<(points_to::DefKey, BasicBlock)>,
    facts: MirFacts,
    locations: Map<String, SourceSpan>,
    resources: Set<String>,
    kinds: Map<String, &'static str>,
    functions: Vec<Function>,
    calls: Map<String, Vec<(String, SourceSpan)>>,
    purity_calls: Map<String, Vec<(String, SourceSpan)>>,
    sync_sites: Vec<(String, String, SourceSpan)>,
    unsafe_sites: Vec<(String, SourceSpan)>,
    atomics: Map<String, bool>,
    atomic_initials: Map<String, i64>,
    bool_initial: Map<String, i64>,
    numeric_initial: Map<String, i64>,
    numeric_locks: Set<(String, Option<String>)>,
    bool_locks: Set<(String, Option<String>)>,
    field_initial: Map<String, Vec<i64>>,
    barrier_counts: Map<String, Option<i64>>,
    semaphore_counts: Map<String, Option<i64>>,
    used_channels: Set<String>,
    channel_caps: Map<String, Option<i64>>,
    std_mpsc_used_span: Option<SourceSpan>,
    synth_helpers: Map<String, Function>,
    tracks_wait: bool,
}

#[derive(Default)]
struct FnState {
    aliases: Map<Local, String>,
    changes: Map<BasicBlock, Vec<(String, bool)>>,
    sites: Vec<(BasicBlock, usize)>,
    local_call_sites: Vec<(BasicBlock, String)>,
    deps: Map<Local, Set<String>>,
    bb_reads: Map<BasicBlock, Vec<(String, String, SourceSpan)>>,
    bb_drops: Map<BasicBlock, Vec<(String, SourceSpan)>>,
    bb_acqs: Map<BasicBlock, Vec<(String, SourceSpan)>>,
    bb_writes: Map<BasicBlock, Vec<(String, SourceSpan, Set<String>)>>,
    bb_decisions: Map<BasicBlock, Set<String>>,
    handles: Map<Local, String>,
    handle_bags: Map<Local, HandleBag>,
    iter_bag_src: Map<Local, Local>,
    scope_handles: Vec<(BasicBlock, String)>,
    explicitly_joined: Set<String>,
    sem_permits: Map<Local, String>,
    bool_reads: Map<Local, String>,
    int_reads: Map<Local, String>,
    lock_ids: Map<BasicBlock, String>,
    conditional: Map<Local, Local>,
    poison_from_lock: Map<Local, Local>,
    pending_lock_kind: Map<Local, (LockKind, LockMethod)>,
    deferred: Set<Local>,
    deferred_sem: Map<Local, String>,
}

fn lower_instance<'tcx>(tcx: TyCtxt<'tcx>, pt: &points_to::PointsToResult, inst: &points_to::InstancePlan, ctx: &mut LowerCtx) {
    let (d, n, body) = (inst.def_id, inst.inst_name.clone(), tcx.optimized_mir(inst.def_id));
    ctx.facts.lock_across_await.extend(effects::collect_lock_across_await(tcx, body, &n));
    let (has_unsafe, u_spans) = effects::collect_unsafe_spans(tcx, d);
    ctx.unsafe_sites.extend(u_spans.iter().map(|s| (n.clone(), span(tcx, *s))));
    let mut eff = Effects { has_unsafe, ..Default::default() };
    if has_unsafe { ctx.facts.soundness_boundary.unsafe_free = false; }
    if body.local_decls.iter().any(|decl| { let t = decl.ty.to_string(); t.contains("dyn ") && !t.contains("Any +") }) { ctx.facts.soundness_boundary.alias_complete = false; }

    let (const_locals, struct_inits) = const_eval::collect_body_inits(tcx, d, body);
    let orderings = const_eval::collect_orderings(tcx, d, body);
    let order_rels = containers::solve_order_relations(tcx, body);
    let loops = containers::detect_iterator_loops(tcx, d, body, &const_locals);
    let resolved_shards = containers::resolve_shard_locks(tcx, body, &inst.locals, &pt.lock_classes, &const_locals, &order_rels, &mut ctx.resources, &mut ctx.kinds, &mut ctx.synth_helpers, &mut ctx.locations);

    let (conditional, poison_from_lock) = effects::collect_lock_downcasts(body);
    let mut st = FnState { conditional, poison_from_lock, ..Default::default() };
    if !inst.reachable_from_main {
        protocol_lower::seed_unreachable_aliases(body, &mut st.aliases);
    }
    for (l, rref) in &inst.locals { if let ResRef::Single(id) = rref { st.aliases.insert(*l, id.clone()); } }

    let mut loop_by_header = Map::<BasicBlock, &BoundedLoop>::new();
    for lp in &loops {
        if lp.has_early_exit { ctx.facts.soundness_boundary.color_complete = false; continue; }
        if let LoopKind::BoundedRange { count } = lp.kind && count > containers::MAX_SPAWN_LOOP_UNROLL {
            ctx.facts.soundness_boundary.color_complete = false;
            protocol_lower::push_unsupported(&mut ctx.facts, "unbounded_spawn_loop", &span(tcx, body.basic_blocks[lp.header].terminator().source_info.span));
            continue;
        }
        loop_by_header.insert(lp.header, lp);
    }

    let mut loop_plans = Map::<BasicBlock, Vec<Option<(Local, String)>>>::new();
    let mut fb = FnBuilder::new(&n, "normal");
    let mut queue = VecDeque::from([(
        START_BLOCK,
        String::new(),
        None::<(BasicBlock, usize)>,
        None::<(Local, String)>,
        Map::<String, SourceSpan>::new(),
    )]);
    let mut visited = Set::<(BasicBlock, String)>::new();
    while let Some((bid, sfx, iter_idx, bound_item, mut cur_held)) = queue.pop_front() {
        let bb = &body.basic_blocks[bid];
        if bb.is_cleanup || !visited.insert((bid, sfx.clone())) { continue; }
        let lbl = |b: BasicBlock, sx: &str| format!("{b:?}{sx}");
        let cur_lbl = lbl(bid, &sfx);
        let mut line = 0usize;

        if sfx.is_empty() && let Some(lp) = loop_by_header.get(&bid) {
            let pos = span(tcx, bb.terminator().source_info.span);
            let plan = match &lp.kind {
                LoopKind::BoundedRange { count } => Some((*count, vec![None; *count])),
                LoopKind::HandleBagJoin { iter_local } => {
                    let bl = st.iter_bag_src.get(iter_local).copied().or_else(|| containers::trace_handle_bag_source(body, *iter_local));
                    match bl.and_then(|l| st.handle_bags.get(&l)) {
                        Some(HandleBag::Known(hs)) => Some((hs.len(), hs.iter().map(|h| lp.item_local.map(|il| (il, h.clone()))).collect())),
                        _ => { ctx.facts.soundness_boundary.color_complete = false; None }
                    }
                }
            };
            if let Some((k, items)) = plan {
                if k == 0 {
                    fb.emit_at(&cur_lbl, &mut line, Op::Goto { target: lbl(lp.exit_bb, "") }, &pos, None);
                    queue.push_back((lp.exit_bb, String::new(), None, None, cur_held));
                } else {
                    let first = items[0].clone();
                    loop_plans.insert(bid, items);
                    fb.emit_at(&cur_lbl, &mut line, Op::Goto { target: lbl(lp.body_entry, "_it0") }, &pos, None);
                    queue.push_back((lp.body_entry, "_it0".into(), Some((bid, 0)), first, cur_held));
                }
                continue;
            }
        }
        if let Some((il, h)) = bound_item { st.handles.insert(il, h); }

        for s in &bb.statements {
            let StatementKind::Assign(pair) = &s.kind else { continue };
            let (dst, rv) = &**pair;
            let pos = span(tcx, s.source_info.span);
            if let Rvalue::Use(Operand::Constant(c), _) = rv && let Some(Scalar::Ptr(ptr, _)) = c.const_.try_to_scalar() && let GlobalAlloc::Static(id) = tcx.global_alloc(ptr.provenance.alloc_id()) {
                st.aliases.insert(dst.local, format!("static_{}", sanitize_name(&tcx.def_path_str(id))));
            }
            let src = match rv { Rvalue::Ref(_, _, p) => Some(*p), Rvalue::Use(op, _) => operand(op), _ => None };
            if ctx.tracks_wait && let Rvalue::Aggregate(k, fields) = rv && let AggregateKind::Adt(id, ..) = &**k && tcx.adt_def(*id).is_struct() {
                for (f, v) in tcx.adt_def(*id).non_enum_variant().fields.iter().zip(fields.iter()) {
                    if let Some(init) = const_eval::eval_operand_i64(tcx, d, body, v) { ctx.field_initial.entry(f.name.to_string()).or_default().push(init); }
                }
            }
            if let Rvalue::BinaryOp(op, args) = rv && let Some(p) = operand(&args.0) && let Some(x) = st.int_reads.get(&p.local) && let Some(v) = const_eval::eval_operand_i64(tcx, d, body, &args.1)
                && let Some(cmp) = match op { BinOp::Eq => Some("=="), BinOp::Ne => Some("!="), BinOp::Le => Some("<="), BinOp::Lt => Some("<"), BinOp::Gt => Some(">"), BinOp::Ge => Some(">="), _ => None }
            { st.bool_reads.insert(dst.local, format!("{x} {cmp} {v}")); }
            let mut carried = Set::new();
            if let Some(p) = src && let Some(from) = st.deps.get(&p.local) { carried.extend(from.iter().cloned()); }
            if let Rvalue::BinaryOp(_, pair) = rv { for op in [&pair.0, &pair.1] { if let Some(p) = operand(op) && let Some(from) = st.deps.get(&p.local) { carried.extend(from.iter().cloned()); } } }
            if let Some(p) = src {
                if let Some(h) = st.handles.get(&p.local).cloned() { st.handles.insert(dst.local, h); }
                if matches!(rv, Rvalue::Use(..)) && let Some(bag) = st.handle_bags.get(&p.local).cloned() { st.handle_bags.insert(dst.local, bag); }
                if let Some(pl) = st.poison_from_lock.get(&dst.local).copied() {
                    if let Some(pk) = st.pending_lock_kind.get(&pl).copied() { st.pending_lock_kind.insert(dst.local, pk); }
                    if let Some(r) = st.aliases.get(&pl).cloned() { st.aliases.insert(dst.local, r); }
                } else if let Some(pk) = st.pending_lock_kind.get(&p.local).copied() { st.pending_lock_kind.insert(dst.local, pk); }
                if st.conditional.get(&p.local) == Some(&dst.local) {
                    if let Some(r) = st.deferred_sem.get(&p.local).cloned() { st.sem_permits.insert(dst.local, r.clone()); st.aliases.insert(dst.local, r.clone()); fb.emit_at(&cur_lbl, &mut line, Op::SemaphoreAcquire { resource: r, count: Some(1) }, &pos, None); }
                    else if let Some(r) = st.aliases.get(&p.local).cloned() {
                        let (lk, lm) = st.pending_lock_kind.get(&p.local).copied().unwrap_or((LockKind::Mutex, LockMethod::Lock));
                        record_acquire(&mut st, &mut cur_held, bid, dst.local, lk, lm, r, &pos, &mut fb, &cur_lbl, &mut line);
                    }
                }
                let pt_res = points_to::resolve_place(body, p, &inst.locals).and_then(|rr| match rr { ResRef::Single(id) => Some(id), ResRef::LockClassElem { class_id, const_idx: Some(k), .. } => Some(format!("{class_id}__s{k}")), _ => None });
                let has_dc = p.projection.iter().any(|e| matches!(e, ProjectionElem::Downcast(..)));
                let fallback = (!has_dc && st.conditional.get(&p.local) != Some(&dst.local)).then(|| p.projection.iter().find_map(|e| match e { ProjectionElem::Field(i, ty) if primitives::is_sync_resource_ty(&ty.to_string()) => Some(effects::place_field_name(body, p).map(|k| format!("lock_{}", sanitize_name(&k))).unwrap_or_else(|| format!("lock{}", i.as_u32()))), _ => None })).flatten();
                if let Some(r) = pt_res.or(fallback).or_else(|| st.aliases.get(&p.local).cloned()) {
                    st.aliases.insert(dst.local, r.clone());
                    if !p.projection.is_empty() && cur_held.contains_key(&r) && !st.conditional.contains_key(&p.local) && matches!(rv, Rvalue::Use(..)) && !matches!(ctx.kinds.get(&r), Some(&"Barrier" | &"Semaphore" | &"Channel" | &"Condvar")) {
                        let ty = body.local_decls[dst.local].ty;
                        if ctx.tracks_wait && (ty.is_bool() || ty.is_integral()) {
                            let (key, fld) = (format!("pred{}", dst.local.as_usize()), effects::place_field_name(body, p));
                            let res = format!("ready_{}_{}", r, fld.as_deref().unwrap_or("value"));
                            if ty.is_bool() { ctx.bool_locks.insert((r.clone(), fld)); st.bool_reads.insert(dst.local, format!("{key} == true")); fb.add_bool_local(&key, false); }
                            else { ctx.numeric_locks.insert((r.clone(), fld)); st.int_reads.insert(dst.local, key.clone()); fb.add_int_local(&key, 0); }
                            fb.emit_at(&cur_lbl, &mut line, Op::ReadShared { resource: res, dst: Some(key) }, &pos, None);
                        }
                        carried.insert(r.clone()); st.bb_reads.entry(bid).or_default().push((r.clone(), format!("{:?}", dst.local), pos.clone())); eff.shared_reads.insert(r.clone()); st.sites.push((bid, ctx.facts.o3_data_guards.len()));
                        ctx.facts.o3_data_guards.push(Access { field: effects::place_field_name(body, p).unwrap_or_else(|| r.clone()), access_kind: AccessKind::Read, required_lock: Some(r), definitely_held_locks: cur_held.keys().cloned().collect(), span: pos.clone() });
                    }
                }
            }
            if dst.projection.is_empty() { st.deps.insert(dst.local, carried.clone()); }
            if !dst.projection.is_empty() && let Some(r) = st.aliases.get(&dst.local) && matches!(ctx.kinds.get(r), Some(&"Mutex" | &"RwLock") | None) {
                let ty = dst.ty(body, tcx).ty;
                if ctx.tracks_wait && (ty.is_bool() || ty.is_integral()) {
                    let fld = effects::place_field_name(body, *dst);
                    let res = format!("ready_{}_{}", r, fld.as_deref().unwrap_or("value"));
                    if ty.is_bool() { ctx.bool_locks.insert((r.clone(), fld)); } else { ctx.numeric_locks.insert((r.clone(), fld)); }
                    if let Rvalue::Use(op, _) = rv && let Some(v) = const_eval::eval_operand_i64(tcx, d, body, op) { fb.emit_at(&cur_lbl, &mut line, Op::WriteShared { resource: res, expr: if ty.is_bool() { (v != 0).to_string() } else { v.to_string() } }, &pos, None); }
                    else { protocol_lower::push_unsupported(&mut ctx.facts, "dynamic_predicate_write", &pos); }
                }
                eff.shared_writes.insert(r.clone()); st.sites.push((bid, ctx.facts.o3_data_guards.len()));
                ctx.facts.o3_data_guards.push(Access { field: effects::place_field_name(body, *dst).unwrap_or_else(|| r.clone()), access_kind: AccessKind::Write, required_lock: Some(r.clone()), definitely_held_locks: cur_held.keys().cloned().collect(), span: pos.clone() });
                st.bb_writes.entry(bid).or_default().push((r.clone(), pos.clone(), carried));
            }
        }

        let t = bb.terminator();
        let pos = span(tcx, t.source_info.span);
        let (mut drop_res, mut drop_sem, mut own_flow) = (None, None, false);
        match &t.kind {
            TerminatorKind::Call { func, args, destination, .. } => {
                let Some((callee, _)) = func.const_fn_def() else { ctx.facts.soundness_boundary.alias_complete = false; fb.emit_at(&cur_lbl, &mut line, Op::Return { value: None }, &pos, None); continue; };
                let (path, prim) = (tcx.def_path_str(callee), primitives::classify_path(&tcx.def_path_str(callee)));
                let arg_place = args.first().and_then(|a| operand(&a.node));
                let arg = arg_place.map(|p| p.local);
                let (binding, bdyn) = if let Some((sr, _)) = resolved_shards.get(&bid) { (Some(sr.clone()), false) } else if let Some(p) = arg_place {
                    match points_to::resolve_place(body, p, &inst.locals) {
                        Some(ResRef::Single(id)) => (Some(id), false),
                        Some(ResRef::Dynamic) => (None, true),
                        Some(ResRef::LockClassElem { class_id, const_idx: Some(k), .. }) => (Some(format!("{class_id}__s{k}")), false),
                        _ => (st.aliases.get(&p.local).cloned(), false),
                    }
                } else { (None, false) };
                match prim {
                    Some(PrimitiveOp::Atomic { method: AtomicMethod::New }) => {
                        if let Some(v) = args.first().and_then(|a| const_eval::eval_local_or_operand_i64(tcx, d, body, &a.node, &const_locals)) {
                            if let Some(meta) = pt.allocs_by_site.get(&(points_to::def_key(d), bid)) { ctx.atomic_initials.insert(meta.id.clone(), v); }
                        } else { protocol_lower::push_unsupported(&mut ctx.facts, "dynamic_atomic_initializer", &pos); }
                    }
                    Some(PrimitiveOp::Atomic { method }) => {
                        ctx.sync_sites.push((n.clone(), path.clone(), pos.clone())); eff.sync_effects.insert(path.clone());
                        let r = binding.unwrap_or_else(|| "atomic_value".into());
                        const_eval::lower_atomic_call(tcx, d, body, bid, method, &path, args, *destination, r, bdyn, &pos, &cur_lbl, &mut line, &mut fb, &const_locals, &orderings, &mut ctx.atomics, &mut eff, &mut ctx.facts);
                    }
                    Some(op @ (PrimitiveOp::Channel { .. } | PrimitiveOp::Barrier { .. } | PrimitiveOp::Semaphore { .. })) => {
                        protocol_lower::lower_counted_or_channel_call(
                            tcx, d, body, bid, op, &path, &n, args, *destination, binding, bdyn, &pos,
                            &cur_lbl, &mut line, &mut fb, &const_locals, &pt.allocs_by_site,
                            &mut ctx.resources, &mut ctx.kinds, &mut ctx.barrier_counts, &mut ctx.semaphore_counts,
                            &mut ctx.used_channels, &mut ctx.std_mpsc_used_span,
                            &mut st.sem_permits, &mut st.deferred_sem, &mut st.deferred, &mut st.aliases,
                            &mut ctx.sync_sites, &mut eff, &mut ctx.facts,
                        );
                    }
                    Some(PrimitiveOp::Thread { method: ThreadMethod::YieldHint }) | Some(PrimitiveOp::Condvar { method: CondvarMethod::New }) | Some(PrimitiveOp::PureDiscriminant) | Some(PrimitiveOp::CheckedArith) => {}
                    Some(PrimitiveOp::Thread { method }) => match method {
                        ThreadMethod::Spawn | ThreadMethod::ScopeSpawn => {
                            ctx.sync_sites.push((n.clone(), path.clone(), pos.clone())); eff.sync_effects.insert(path.clone());
                            let ix = usize::from(method == ThreadMethod::ScopeSpawn);
                            let target = inst.spawn_targets.get(&bid).cloned().or_else(|| args.get(ix).and_then(|a| match a.node.ty(body, tcx).kind() { ty::Closure(id, _) | ty::FnDef(id, _) => Some(role(&tcx.def_path_str(*id))), _ => None }));
                            if iter_idx.is_none() && containers::block_in_any_cycle(body, bid) {
                                ctx.facts.soundness_boundary.color_complete = false;
                            } else if let Some(tf) = target {
                                let h = format!("{}{}{}", if method == ThreadMethod::ScopeSpawn { "sh" } else { "h" }, destination.local.as_usize(), sfx);
                                st.handles.insert(destination.local, h.clone());
                                if method == ThreadMethod::ScopeSpawn { st.scope_handles.push((bid, h.clone())); }
                                fb.emit_at(&cur_lbl, &mut line, Op::Spawn { func: tf, args: vec![], handle: h }, &pos, None);
                            } else { ctx.facts.soundness_boundary.color_complete = false; }
                        }
                        ThreadMethod::Scope => {
                            ctx.sync_sites.push((n.clone(), path.clone(), pos.clone())); eff.sync_effects.insert(path.clone());
                            let target = inst.scope_targets.get(&bid).cloned().or_else(|| args.first().and_then(|a| match a.node.ty(body, tcx).kind() { ty::Closure(id, _) | ty::FnDef(id, _) => Some(role(&tcx.def_path_str(*id))), _ => None }));
                            if let Some(tf) = target { ctx.calls.entry(n.clone()).or_default().push((tf.clone(), pos.clone())); ctx.purity_calls.entry(n.clone()).or_default().push((tf.clone(), pos.clone())); fb.emit_at(&cur_lbl, &mut line, Op::Func { func: tf, args: vec![], dst: None }, &pos, None); }
                            else { ctx.facts.soundness_boundary.color_complete = false; }
                        }
                        ThreadMethod::Join => { if let Some(h) = arg.and_then(|a| st.handles.get(&a)).cloned() { st.explicitly_joined.insert(h.clone()); fb.emit_at(&cur_lbl, &mut line, Op::Join { handle: h }, &pos, None); } else { ctx.facts.soundness_boundary.color_complete = false; } }
                        ThreadMethod::YieldHint => {}
                    },
                    Some(PrimitiveOp::Condvar { method }) => {
                        let cond = binding.unwrap_or_else(|| "condition".into());
                        ctx.resources.insert(cond.clone()); ctx.kinds.insert(cond.clone(), "Condvar"); ctx.sync_sites.push((n.clone(), path.clone(), pos.clone())); eff.sync_effects.insert(path.clone());
                        if method == CondvarMethod::Wait {
                            let lres = args.get(1).and_then(|a| operand(&a.node)).and_then(|p| points_to::resolve_place(body, p, &inst.locals).and_then(|rr| match rr { ResRef::Single(id) => Some(id), _ => None }).or_else(|| st.aliases.get(&p.local).cloned()));
                            if let Some(lk) = lres { st.aliases.insert(destination.local, lk.clone()); fb.emit_at(&cur_lbl, &mut line, Op::CondvarWait { condvar: cond, lock: lk }, &pos, None); }
                            else { ctx.facts.soundness_boundary.alias_complete = false; }
                        } else { fb.emit_at(&cur_lbl, &mut line, if method == CondvarMethod::NotifyOne { Op::CondvarNotify { condvar: cond } } else { Op::CondvarNotifyAll { condvar: cond } }, &pos, None); }
                    }
                    Some(PrimitiveOp::Lock { kind, method: LockMethod::New, .. }) => {
                        let lock = pt.allocs_by_site.get(&(points_to::def_key(d), bid)).map(|m| m.id.clone()).unwrap_or_else(|| if kind == LockKind::RwLock { "rwlock".into() } else { "mutex".into() });
                        if ctx.seen_inits.insert((points_to::def_key(d), bid)) && let Some(aop) = args.first().map(|a| &a.node) { ctx.initializations.push(const_eval::build_init_state(tcx, d, body, &inst.base_name, &lock, aop, &const_locals, &struct_inits, pos.clone())); }
                        if body.local_decls[destination.local].ty.to_string().contains("Mutex<bool>") { if let Some(v) = args.first().and_then(|a| const_eval::eval_local_or_operand_i64(tcx, d, body, &a.node, &const_locals)) { ctx.bool_initial.insert(lock, v); } }
                        else if kind == LockKind::Mutex && let Some(v) = args.first().and_then(|a| const_eval::eval_local_or_operand_i64(tcx, d, body, &a.node, &const_locals)) { ctx.numeric_initial.insert(lock, v); }
                    }
                    Some(PrimitiveOp::Lock { lib, kind, method }) => {
                        let rw = kind == LockKind::RwLock;
                        if bdyn { ctx.facts.soundness_boundary.alias_complete = false; }
                        let r = binding.unwrap_or_else(|| { if inst.reachable_from_main { ctx.facts.soundness_boundary.alias_complete = false; } if rw { "rwlock".into() } else { "mutex".into() } });
                        ctx.kinds.insert(r.clone(), if rw { "RwLock" } else { "Mutex" });
                        if cur_held.contains_key(&r) && resolved_shards.get(&bid).and_then(|x| x.1.as_ref()).is_none() { protocol_lower::push_unsupported(&mut ctx.facts, "nested_same_guard", &pos); }
                        if let Some((_, Some(helper))) = resolved_shards.get(&bid) && helper.starts_with("__concverify_reenter_") {
                            ctx.resources.insert(r.clone()); ctx.sync_sites.push((n.clone(), path.clone(), pos.clone())); eff.sync_effects.insert(path.clone());
                            fb.emit_at(&cur_lbl, &mut line, Op::Func { func: helper.clone(), args: vec![], dst: None }, &pos, None);
                        } else {
                            st.lock_ids.insert(bid, r.clone()); ctx.resources.insert(r.clone()); st.aliases.insert(destination.local, r.clone()); ctx.sync_sites.push((n.clone(), path.clone(), pos.clone())); eff.sync_effects.insert(path.clone());
                            if let Some((_, Some(helper))) = resolved_shards.get(&bid) && helper.starts_with("__concverify_rev_") {
                                fb.emit_at(&cur_lbl, &mut line, Op::Func { func: helper.clone(), args: vec![], dst: None }, &pos, None);
                                record_acquire(&mut st, &mut cur_held, bid, destination.local, kind, method, r, &pos, &mut fb, &cur_lbl, &mut line);
                            } else {
                                let is_try = matches!(method, LockMethod::TryLock | LockMethod::TryRead | LockMethod::TryWrite);
                                let by_try = !is_try && !primitives::is_direct_lock_guard_lib(lib) && t.successors().next().is_some_and(|nx| matches!(body.basic_blocks[nx].terminator().kind, TerminatorKind::Call { destination, .. } if st.conditional.contains_key(&destination.local)));
                                if !primitives::is_direct_lock_guard_lib(lib) && (is_try || st.conditional.contains_key(&destination.local) || by_try) { st.deferred.insert(destination.local); st.pending_lock_kind.insert(destination.local, (kind, method)); }
                                else { record_acquire(&mut st, &mut cur_held, bid, destination.local, kind, method, r, &pos, &mut fb, &cur_lbl, &mut line); }
                            }
                        }
                    }
                    Some(PrimitiveOp::PoisonIntoInner) => {
                        if let Some(a) = arg && let Some((lk, lm)) = st.pending_lock_kind.remove(&a) && let Some(r) = binding.clone() {
                            st.lock_ids.entry(bid).or_insert_with(|| r.clone());
                            record_acquire(&mut st, &mut cur_held, bid, destination.local, lk, lm, r, &pos, &mut fb, &cur_lbl, &mut line);
                        } else if let Some(r) = binding { st.aliases.insert(destination.local, r); }
                    }
                    Some(PrimitiveOp::TryBranch | PrimitiveOp::TryFromResidual) => if let Some(a) = arg {
                        if let Some(r) = st.deferred_sem.get(&a).cloned() { st.deferred_sem.insert(destination.local, r); st.deferred.insert(destination.local); }
                        else if let Some(pk) = st.pending_lock_kind.get(&a).copied() { st.pending_lock_kind.insert(destination.local, pk); st.deferred.insert(destination.local); }
                        if st.conditional.contains_key(&destination.local) && let Some(r) = binding { st.aliases.insert(destination.local, r); }
                    },
                    Some(PrimitiveOp::Drop) => if let Some(p) = arg_place {
                        let dty = p.ty(body, tcx).ty.to_string();
                        if let Some(sr) = st.sem_permits.remove(&p.local) { drop_sem = Some(sr); }
                        else if primitives::classify_guard_type(&dty) == Some(primitives::GuardKind::SemaphorePermit) && let Some(sr) = st.aliases.get(&p.local).cloned() { drop_sem = Some(sr); }
                        else if primitives::is_guard_or_lock_result_ty(&dty) { drop_res = binding; }
                    },
                    Some(PrimitiveOp::Deref | PrimitiveOp::TransparentWrapper) => {
                        let is_u = path.ends_with("::unwrap") || path.ends_with("::expect");
                        if is_u { eff.may_panic = true; }
                        if let Some(a) = arg && is_u {
                            if let Some(sr) = st.deferred_sem.remove(&a) { st.sem_permits.insert(destination.local, sr.clone()); st.aliases.insert(destination.local, sr.clone()); fb.emit_at(&cur_lbl, &mut line, Op::SemaphoreAcquire { resource: sr, count: Some(1) }, &pos, None); }
                            else if let Some((lk, lm)) = st.pending_lock_kind.remove(&a) && matches!(lm, LockMethod::TryLock | LockMethod::TryRead | LockMethod::TryWrite) && let Some(r) = binding.clone() {
                                st.lock_ids.entry(bid).or_insert_with(|| r.clone());
                                record_acquire(&mut st, &mut cur_held, bid, destination.local, lk, lm, r, &pos, &mut fb, &cur_lbl, &mut line);
                            } else if let Some(r) = binding { st.aliases.insert(destination.local, r); }
                        } else if let Some(r) = binding { st.aliases.insert(destination.local, r); }
                    }
                    Some(PrimitiveOp::ArcNew | PrimitiveOp::ArcClone | PrimitiveOp::BoxNew) => { if let Some(r) = binding { st.aliases.insert(destination.local, r); } }
                    Some(PrimitiveOp::Container(cop)) => containers::lower_container_call(tcx, d, body, bid, cop, callee, &path, args, *destination, &pos, &cur_lbl, &mut line, &mut fb, &const_locals, &mut st.handles, &mut st.handle_bags, &mut st.iter_bag_src, &mut eff, &mut ctx.facts),
                    Some(PrimitiveOp::ClosureCall(_)) => {
                        let target = inst.call_targets.get(&bid).cloned().or_else(|| args.first().and_then(|a| match a.node.ty(body, tcx).peel_refs().kind() { ty::Closure(id, _) | ty::FnDef(id, _) => Some(role(&tcx.def_path_str(*id))), _ => None }));
                        if let Some(tf) = target { ctx.calls.entry(n.clone()).or_default().push((tf.clone(), pos.clone())); ctx.purity_calls.entry(n.clone()).or_default().push((tf.clone(), pos.clone())); st.local_call_sites.push((bid, tf.clone())); fb.emit_at(&cur_lbl, &mut line, Op::Func { func: tf, args: vec![], dst: None }, &pos, None); }
                        else { ctx.facts.soundness_boundary.color_complete = false; protocol_lower::push_unsupported(&mut ctx.facts, &path, &pos); }
                    }
                    None if effects::is_poison_recover_call(tcx, &path, args, body, destination.local) => {
                        if let Some(a) = arg && let Some((lk, lm)) = st.pending_lock_kind.remove(&a) && let Some(r) = binding.clone() {
                            st.lock_ids.entry(bid).or_insert_with(|| r.clone());
                            record_acquire(&mut st, &mut cur_held, bid, destination.local, lk, lm, r, &pos, &mut fb, &cur_lbl, &mut line);
                        } else if let Some(r) = binding { st.aliases.insert(destination.local, r); }
                    }
                    None if callee.is_local() => {
                        let target = inst.call_targets.get(&bid).cloned().unwrap_or_else(|| role(&path));
                        let bt = inst.call_base_names.get(&bid).cloned().unwrap_or_else(|| role(&path));
                        ctx.calls.entry(n.clone()).or_default().push((target.clone(), pos.clone())); ctx.purity_calls.entry(n.clone()).or_default().push((bt, pos.clone())); st.local_call_sites.push((bid, target.clone()));
                        fb.emit_at(&cur_lbl, &mut line, Op::Func { func: target, args: vec![], dst: None }, &pos, None);
                    }
                    None => match effects::classify_external_call(tcx, callee, &path, body, args, *destination) {
                        SyncRelevance::BenignStdNoOp { may_panic } => eff.may_panic |= may_panic,
                        SyncRelevance::Unmodeled => {
                            if path.contains("::sync::") || path.contains("::thread::") { eff.sync_effects.insert(path.clone()); ctx.sync_sites.push((n.clone(), path.clone(), pos.clone())); }
                            protocol_lower::push_unsupported(&mut ctx.facts, &path, &pos);
                        }
                    },
                }
            }
            TerminatorKind::Drop { place, .. } => {
                let dty = place.ty(body, tcx).ty.to_string();
                if let Some(sr) = st.sem_permits.remove(&place.local) { drop_sem = Some(sr); }
                else if primitives::classify_guard_type(&dty) == Some(primitives::GuardKind::SemaphorePermit) && let Some(sr) = st.aliases.get(&place.local).cloned() { drop_sem = Some(sr); }
                else if !st.conditional.contains_key(&place.local) && !st.deferred.contains(&place.local) && primitives::is_guard_or_lock_result_ty(&dty) && let Some(r) = st.aliases.get(&place.local) && matches!(ctx.kinds.get(r), Some(&"Mutex" | &"RwLock")) { drop_res = Some(r.clone()); }
            }
            TerminatorKind::SwitchInt { discr, .. } => { if let Some(p) = operand(discr) && let Some(from) = st.deps.get(&p.local) { st.bb_decisions.entry(bid).or_default().extend(from.iter().cloned()); } }
            TerminatorKind::Assert { .. } => eff.may_panic = true,
            TerminatorKind::Return => { for (_, h) in &st.scope_handles { if !st.explicitly_joined.contains(h) { fb.emit_at(&cur_lbl, &mut line, Op::Join { handle: h.clone() }, &pos, None); } } fb.emit_at(&cur_lbl, &mut line, Op::Return { value: None }, &pos, None); own_flow = true; }
            TerminatorKind::Unreachable | TerminatorKind::Goto { .. } => {}
            _ => protocol_lower::push_unsupported(&mut ctx.facts, "unmodeled_terminator", &pos),
        }
        if let Some(sr) = drop_sem { fb.emit_at(&cur_lbl, &mut line, Op::SemaphoreRelease { resource: sr, count: Some(1) }, &pos, None); }
        if let Some(r) = drop_res { st.changes.entry(bid).or_default().push((r.clone(), false)); cur_held.remove(&r); st.bb_drops.entry(bid).or_default().push((r.clone(), pos.clone())); fb.emit_at(&cur_lbl, &mut line, if ctx.kinds.get(&r) == Some(&"RwLock") { Op::RwLockUnlock { resource: r } } else { Op::MutexUnlock { resource: r } }, &pos, None); }
        if own_flow { continue; }
        if let Some((hdr, r)) = iter_idx && let Some(lp) = loop_by_header.get(&hdr) && lp.back_edges.contains(&bid) {
            let plan = &loop_plans[&hdr];
            if r + 1 < plan.len() {
                let nl = format!("_it{}", r + 1);
                fb.emit_at(&cur_lbl, &mut line, Op::Goto { target: lbl(lp.body_entry, &nl) }, &pos, None);
                queue.push_back((lp.body_entry, nl, Some((hdr, r + 1)), plan[r + 1].clone(), cur_held));
            } else {
                fb.emit_at(&cur_lbl, &mut line, Op::Goto { target: lbl(lp.exit_bb, "") }, &pos, None);
                queue.push_back((lp.exit_bb, String::new(), None, None, cur_held));
            }
            continue;
        }
        let mut succs: Vec<_> = t.successors().filter(|j| !body.basic_blocks[*j].is_cleanup && !matches!(body.basic_blocks[*j].terminator().kind, TerminatorKind::Unreachable)).collect();
        succs.dedup();
        if let TerminatorKind::SwitchInt { discr, targets } = &t.kind && succs.len() > 1 {
            let (mut guard, mut yes, mut no) = (operand(discr).and_then(|p| st.bool_reads.get(&p.local)).cloned(), targets.target_for_value(1), targets.target_for_value(0));
            if let Some(x) = operand(discr).and_then(|p| st.int_reads.get(&p.local)) && targets.iter().count() == 1 && let Some((v, dest)) = targets.iter().next() { guard = Some(format!("{x} == {v}")); yes = dest; no = targets.otherwise(); }
            if let Some(key) = guard { fb.emit_at(&cur_lbl, &mut line, Op::Branch { nondeterministic: false, cond: key, then: lbl(yes, &sfx), else_target: lbl(no, &sfx) }, &pos, None); }
            else { for (idx, sc) in succs.iter().enumerate().take(succs.len() - 1) { let nx = if idx + 2 == succs.len() { lbl(succs[idx + 1], &sfx) } else { format!("{cur_lbl}_{}", line + 1) }; fb.emit_at(&cur_lbl, &mut line, Op::Branch { nondeterministic: true, cond: "0 == 0".into(), then: lbl(*sc, &sfx), else_target: nx }, &pos, None); } }
            for sc in succs { queue.push_back((sc, sfx.clone(), iter_idx, None, cur_held.clone())); }
        } else if let Some(&j) = succs.first() { fb.emit_at(&cur_lbl, &mut line, Op::Goto { target: lbl(j, &sfx) }, &pos, None); queue.push_back((j, sfx.clone(), iter_idx, None, cur_held)); }
        else { fb.emit_at(&cur_lbl, &mut line, Op::Return { value: None }, &pos, None); }
    }

    let (ins, may_ins) = effects::solve_cfg_locksets(body, &st.changes);
    ctx.facts.toctou_splits.extend(effects::find_toctou_splits(body, &n, &st.bb_reads, &st.bb_drops, &st.bb_acqs, &st.bb_writes, &st.bb_decisions));
    for (cbid, cname) in st.local_call_sites {
        let mut h = ins.get(&cbid).cloned().unwrap_or_default();
        for (r, acq) in st.changes.get(&cbid).into_iter().flatten() { if *acq { h.insert(r.clone()); } else { h.remove(r); } }
        ctx.call_held_edges.push((n.clone(), cname, h));
    }
    for (bid, idx) in st.sites { ctx.all_o3_sites.push((n.clone(), bid, idx)); }
    ctx.inst_ins.insert(n.clone(), ins.clone());
    if effects::has_unresolved_return_guard(body, &may_ins, &st.changes) { protocol_lower::push_unsupported(&mut ctx.facts, "unresolved_guard_drop", &span(tcx, body.span)); }
    for (start, r) in &st.lock_ids { if ins.get(start).is_some_and(Set::is_empty) { ctx.sections.push(crate::section::extract(tcx, d, body, *start, &n, r, &st.lock_ids)); } }
    ctx.functions.push(fb.finish(&mut ctx.locations));
    ctx.facts.effects.insert(n, eff);
}

pub fn extract(tcx: TyCtxt<'_>, map: Option<&Value>, entry_cfg: &EntryConfig) -> SyncIR {
    let pt = points_to::analyze(tcx, entry_cfg);
    let mut ctx = LowerCtx::default();
    protocol_lower::seed_alloc_metadata(&pt.allocs_by_id, &mut ctx.atomic_initials, &mut ctx.barrier_counts, &mut ctx.semaphore_counts, &mut ctx.channel_caps);
    ctx.tracks_wait = protocol_lower::has_condvar_in_crate(tcx);
    ctx.facts.soundness_boundary = SoundnessBoundary { unsafe_free: true, color_complete: pt.color_complete, alias_complete: pt.alias_complete, ..Default::default() };
    for inst in &pt.instances { lower_instance(tcx, &pt, inst, &mut ctx); }
    ctx.functions.extend(ctx.synth_helpers.into_values());
    protocol_lower::emit_synth_entry(&pt.entry_plan.mode, &mut ctx.functions, &mut ctx.locations, &mut ctx.facts.effects);
    effects::propagate_interprocedural_facts(&mut ctx.facts, &ctx.calls, ctx.call_held_edges, ctx.all_o3_sites, &ctx.inst_ins);
    if let Some(m) = map { effects::check_codegen_map_purity(m, &mut ctx.facts, &ctx.functions, &ctx.locations, &ctx.calls, &ctx.purity_calls, &ctx.sync_sites, &ctx.unsafe_sites); }
    if !ctx.facts.effects.contains_key("main") { ctx.facts.soundness_boundary.color_complete = false; }
    let (defs, protection) = protocol_lower::finalize_resources(
        &mut ctx.resources, &ctx.kinds, &ctx.barrier_counts, &ctx.semaphore_counts, &ctx.used_channels,
        &ctx.channel_caps, ctx.std_mpsc_used_span, &ctx.atomics, &ctx.atomic_initials,
        &ctx.bool_locks, &ctx.bool_initial, &ctx.numeric_locks, &ctx.numeric_initial, &ctx.field_initial, &mut ctx.facts,
    );
    let program = protocol_lower::build_program("main::main", &ctx.resources, ctx.facts.effects.keys().cloned().collect(), defs, protection, ctx.functions, &ctx.calls);
    SyncIR { schema: Schema::V1, program, facts: ctx.facts, locations: ctx.locations, sections: ctx.sections, initializations: ctx.initializations }
}
