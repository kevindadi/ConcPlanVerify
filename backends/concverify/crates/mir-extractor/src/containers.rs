//! Container, loop-spawn handle-bag, and sharded lock-family (`LockClass`) analysis.
//!
//! Provides:
//! 1. Bounded natural-loop detection & unrolling for `for _ in 0..K { handles.push(spawn(..)); }`
//!    and `for h in handles { h.join(); }` (`MAX_SPAWN_LOOP_UNROLL = 16`), plus
//!    `(0..K).map(|_| spawn(..)).collect::<Vec<JoinHandle<_>>>()`.
//! 2. Parametric 2-shard lock-class (`LockClass`) modeling with CFG `OrderRel`
//!    relational dataflow proving canonical dual-shard ordering (`i < j`), while
//!    catching self-deadlock (`i == j` unguarded) and unordered ABBA (`i != j`
//!    without `i < j`) bugs.

use crate::const_eval::{self, operand};
use crate::primitives::{self, ContainerOp, LockKind, PrimitiveOp, ThreadMethod};
use rustc_hir::def_id::DefId;
use rustc_middle::mir::*;
use rustc_middle::ty::{self, TyCtxt};
use std::collections::{BTreeMap as Map, BTreeSet as Set, VecDeque};

pub const MAX_SPAWN_LOOP_UNROLL: usize = 16;

/// Metadata for a disjoint sharded lock collection (`Vec<Mutex<T>>`, `[Mutex<T>; N]`,
/// `HashMap<K, Arc<Mutex<T>>>`, etc.).
#[derive(Debug, Clone)]
pub struct LockClassMeta {
    #[allow(dead_code)]
    pub class_id: String,
    #[allow(dead_code)]
    pub lock_kind: LockKind,
    pub all_const_indexed: bool,
    pub const_indices: Set<i64>,
    pub dynamic_indexed: bool,
    #[allow(dead_code)]
    pub shard_count: Option<i64>,
}

/// Abstract state of a `Vec<JoinHandle<T>>` handle bag.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum HandleBag {
    Known(Vec<String>),
    Dynamic,
}

/// True for container types wrapping a `Mutex` or `RwLock` (e.g. `Vec<Mutex<T>>`,
/// `[RwLock<T>; N]`, `HashMap<K, Arc<Mutex<T>>>`).
pub fn is_lock_container_ty(ty_str: &str) -> bool {
    let has_lock = ty_str.contains("Mutex<") || ty_str.contains("RwLock<");
    if !has_lock
        || ty_str.contains("MutexGuard<")
        || ty_str.contains("RwLockReadGuard<")
        || ty_str.contains("RwLockWriteGuard<")
    {
        return false;
    }
    ty_str.contains("Vec<")
        || ty_str.contains("HashMap<")
        || ty_str.contains("BTreeMap<")
        || ty_str.starts_with('[')
        || ty_str.starts_with("&[")
        || ty_str.starts_with("&mut [")
}

/// True only for **direct owned value** lock containers (`&[Mutex<T>]`,
/// `&Vec<Mutex<T>>`, `[RwLock<T>; N]`) — explicitly rejects `Arc<Mutex<T>>`
/// containers passed in as uninstantiated parameters so `dynamic_alias` stays fail-closed!
pub fn is_owned_value_lock_container_ty(ty_str: &str) -> bool {
    if !is_lock_container_ty(ty_str) {
        return false;
    }
    !ty_str.contains("Arc<")
}

/// Extract the `LockKind` of elements inside a lock container type.
pub fn container_lock_kind(ty_str: &str) -> Option<LockKind> {
    if ty_str.contains("RwLock<") {
        Some(LockKind::RwLock)
    } else if ty_str.contains("Mutex<") {
        Some(LockKind::Mutex)
    } else {
        None
    }
}

/// True when `ty` is `Vec<JoinHandle<...>>` or `Vec<ScopedJoinHandle<...>>`.
pub fn is_join_handle_vec_ty(ty_str: &str) -> bool {
    ty_str.contains("Vec<") && (ty_str.contains("JoinHandle<") || ty_str.contains("ScopedJoinHandle<"))
}

/// Bounded iterator loop descriptor detected on MIR CFG.
#[derive(Debug, Clone)]
pub enum LoopKind {
    BoundedRange { count: usize },
    HandleBagJoin { iter_local: Local },
}

#[derive(Debug, Clone)]
pub struct BoundedLoop {
    pub header: BasicBlock,
    pub body_entry: BasicBlock,
    pub exit_bb: BasicBlock,
    pub back_edges: Set<BasicBlock>,
    pub kind: LoopKind,
    /// Local assigned the `Option::Some.0` element in `body_entry`.
    pub item_local: Option<Local>,
    pub has_early_exit: bool,
}

/// Compute predecessors for non-cleanup basic blocks.
pub fn compute_preds(body: &Body<'_>) -> Map<BasicBlock, Vec<BasicBlock>> {
    let mut preds = Map::<BasicBlock, Vec<BasicBlock>>::new();
    for (bid, bb) in body
        .basic_blocks
        .iter_enumerated()
        .filter(|(_, b)| !b.is_cleanup)
    {
        for succ in bb.terminator().successors() {
            if !body.basic_blocks[succ].is_cleanup {
                preds.entry(succ).or_default().push(bid);
            }
        }
    }
    preds
}

/// Collect the set of basic blocks inside a natural loop with `header` and
/// back-edge sources `latches`.
fn natural_loop_blocks(
    header: BasicBlock,
    latches: &[BasicBlock],
    preds: &Map<BasicBlock, Vec<BasicBlock>>,
) -> Set<BasicBlock> {
    let mut loop_set = Set::from([header]);
    let mut stack = Vec::new();
    for &l in latches {
        if loop_set.insert(l) {
            stack.push(l);
        }
    }
    while let Some(n) = stack.pop() {
        if let Some(ps) = preds.get(&n) {
            for &p in ps {
                if loop_set.insert(p) {
                    stack.push(p);
                }
            }
        }
    }
    loop_set
}

/// Determine whether a basic block `bb` can reach `target` (used for cycle detection).
pub fn block_in_any_cycle(body: &Body<'_>, target: BasicBlock) -> bool {
    let mut seen = Set::new();
    let mut q = VecDeque::new();
    for succ in body.basic_blocks[target].terminator().successors() {
        if !body.basic_blocks[succ].is_cleanup && seen.insert(succ) {
            q.push_back(succ);
        }
    }
    while let Some(b) = q.pop_front() {
        if b == target {
            return true;
        }
        for succ in body.basic_blocks[b].terminator().successors() {
            if !body.basic_blocks[succ].is_cleanup && seen.insert(succ) {
                q.push_back(succ);
            }
        }
    }
    false
}

fn is_direct_or_reborrow(p: Place<'_>) -> bool {
    p.projection.is_empty()
        || (p.projection.len() == 1 && matches!(p.projection[0], ProjectionElem::Deref))
}

/// Resolve the static iteration count of a `Range<T>`, `RangeInclusive<T>`,
/// or `[T; N]` operand feeding `IntoIterator::into_iter`.
pub fn resolve_iter_range_count<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    iter_src: Local,
    const_locals: &Map<Local, sync_ir::sync::Expr>,
) -> Option<usize> {
    let mut cur = iter_src;
    let mut seen = Set::new();
    for _ in 0..8 {
        if !seen.insert(cur) {
            break;
        }
        // Check array length directly from type `[T; N]`.
        let ty = body.local_decls[cur].ty.peel_refs();
        if let ty::Array(_, len_const) = ty.kind() {
            if let Some(v) = len_const.try_to_target_usize(tcx) {
                return usize::try_from(v).ok();
            }
        }
        let mut next = None;
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                let StatementKind::Assign(pair) = &stmt.kind else {
                    continue;
                };
                if pair.0.local != cur || !pair.0.projection.is_empty() {
                    continue;
                }
                match &pair.1 {
                    Rvalue::Use(op, _) => {
                        if let Some(p) = operand(op)
                            && p.projection.is_empty()
                        {
                            next = Some(p.local);
                        }
                    }
                    Rvalue::Ref(_, _, p) if is_direct_or_reborrow(*p) => {
                        next = Some(p.local);
                    }
                    Rvalue::Aggregate(agg, fields) => {
                        if let AggregateKind::Adt(id, ..) = &**agg {
                            let path = tcx.def_path_str(*id);
                            if (path.ends_with("::Range") || path.contains("ops::range::Range"))
                                && !path.contains("Inclusive")
                                && fields.len() == 2
                            {
                                let f0 = fields.iter().next()?;
                                let f1 = fields.iter().nth(1)?;
                                let start = const_eval::eval_local_or_operand_i64(
                                    tcx,
                                    def_id,
                                    body,
                                    f0,
                                    const_locals,
                                )?;
                                let end = const_eval::eval_local_or_operand_i64(
                                    tcx,
                                    def_id,
                                    body,
                                    f1,
                                    const_locals,
                                )?;
                                return Some(if end > start { (end - start) as usize } else { 0 });
                            }
                        }
                    }
                    _ => {}
                }
            }
            if let TerminatorKind::Call {
                func,
                args,
                destination,
                ..
            } = &bb.terminator().kind
                && destination.local == cur
                && let Some((callee, _)) = func.const_fn_def()
            {
                let cpath = tcx.def_path_str(callee);
                if cpath.contains("RangeInclusive") && cpath.ends_with("::new") && args.len() == 2 {
                    let start = const_eval::eval_local_or_operand_i64(
                        tcx,
                        def_id,
                        body,
                        &args[0].node,
                        const_locals,
                    )?;
                    let end = const_eval::eval_local_or_operand_i64(
                        tcx,
                        def_id,
                        body,
                        &args[1].node,
                        const_locals,
                    )?;
                    return Some(if end >= start {
                        (end - start + 1) as usize
                    } else {
                        0
                    });
                }
                if matches!(
                    primitives::classify_path(&cpath),
                    Some(PrimitiveOp::Container(ContainerOp::IntoIter))
                ) && let Some(p) = args.first().and_then(|a| operand(&a.node))
                {
                    next = Some(p.local);
                }
            }
        }
        if let Some(n) = next {
            cur = n;
        } else {
            break;
        }
    }
    None
}

/// Find the origin `Vec<JoinHandle>` / `IntoIter` local for an iterator `iter_local`.
pub fn trace_handle_bag_source<'tcx>(body: &Body<'tcx>, iter_local: Local) -> Option<Local> {
    let mut cur = iter_local;
    let mut seen = Set::new();
    for _ in 0..8 {
        if !seen.insert(cur) {
            break;
        }
        let ty_str = body.local_decls[cur].ty.to_string();
        if is_join_handle_vec_ty(&ty_str) {
            return Some(cur);
        }
        let mut next = None;
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && pair.0.local == cur
                    && pair.0.projection.is_empty()
                {
                    match &pair.1 {
                        Rvalue::Use(op, _) => {
                            if let Some(p) = operand(op)
                                && p.projection.is_empty()
                            {
                                next = Some(p.local);
                            }
                        }
                        Rvalue::Ref(_, _, p) if is_direct_or_reborrow(*p) => next = Some(p.local),
                        _ => {}
                    }
                }
            }
            if let TerminatorKind::Call {
                args, destination, ..
            } = &bb.terminator().kind
                && destination.local == cur
                && let Some(p) = args.first().and_then(|a| operand(&a.node))
                && p.projection.is_empty()
            {
                let sty = body.local_decls[p.local].ty.to_string();
                if is_join_handle_vec_ty(&sty) || sty.contains("IntoIter<") {
                    next = Some(p.local);
                }
            }
        }
        if let Some(n) = next {
            cur = n;
        } else {
            break;
        }
    }
    None
}

/// Detect `for` iterator loops in `body` whose body contains `spawn` or `join`.
pub fn detect_iterator_loops<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    const_locals: &Map<Local, sync_ir::sync::Expr>,
) -> Vec<BoundedLoop> {
    let preds = compute_preds(body);
    let mut out = Vec::new();
    for (header, bb) in body
        .basic_blocks
        .iter_enumerated()
        .filter(|(_, b)| !b.is_cleanup)
    {
        let TerminatorKind::Call {
            func,
            args,
            destination,
            target: Some(switch_bb),
            ..
        } = &bb.terminator().kind
        else {
            continue;
        };
        let Some((callee, _)) = func.const_fn_def() else {
            continue;
        };
        let cpath = tcx.def_path_str(callee);
        if !matches!(
            primitives::classify_path(&cpath),
            Some(PrimitiveOp::Container(ContainerOp::IterNext))
        ) {
            continue;
        }
        let TerminatorKind::SwitchInt { targets, .. } = &body.basic_blocks[*switch_bb].terminator().kind
        else {
            continue;
        };
        let exit_bb = targets.target_for_value(0);
        let body_entry = targets.target_for_value(1);
        if exit_bb == body_entry {
            continue;
        }
        // Gather back-edges reaching `header` from blocks reachable from `body_entry`.
        let mut reachable = Set::new();
        let mut q = VecDeque::from([body_entry]);
        while let Some(b) = q.pop_front() {
            if b == header || b == exit_bb || body.basic_blocks[b].is_cleanup {
                continue;
            }
            if reachable.insert(b) {
                for s in body.basic_blocks[b].terminator().successors() {
                    if !body.basic_blocks[s].is_cleanup {
                        q.push_back(s);
                    }
                }
            }
        }
        let latches: Vec<BasicBlock> = preds
            .get(&header)
            .into_iter()
            .flatten()
            .copied()
            .filter(|p| reachable.contains(p))
            .collect();
        if latches.is_empty() {
            continue;
        }
        let mut loop_blocks = natural_loop_blocks(header, &latches, &preds);
        loop_blocks.insert(*switch_bb);

        let mut has_spawn = false;
        let mut has_join = false;
        let mut has_early_exit = false;
        for &lb in &loop_blocks {
            let term = body.basic_blocks[lb].terminator();
            if let TerminatorKind::Call { func: f, .. } = &term.kind
                && let Some((c, _)) = f.const_fn_def()
            {
                match primitives::classify_path(&tcx.def_path_str(c)) {
                    Some(PrimitiveOp::Thread {
                        method: ThreadMethod::Spawn | ThreadMethod::ScopeSpawn,
                    }) => has_spawn = true,
                    Some(PrimitiveOp::Thread {
                        method: ThreadMethod::Join,
                    }) => has_join = true,
                    _ => {}
                }
            }
            if matches!(term.kind, TerminatorKind::Return) {
                has_early_exit = true;
            }
            if lb != *switch_bb {
                for succ in term.successors() {
                    if !body.basic_blocks[succ].is_cleanup
                        && !loop_blocks.contains(&succ)
                        && succ != exit_bb
                    {
                        has_early_exit = true;
                    }
                }
            }
        }
        if !has_spawn && !has_join {
            continue;
        }

        // Identify the `Some.0` local assigned at start of `body_entry`.
        let item_local = body.basic_blocks[body_entry].statements.iter().find_map(|st| {
            if let StatementKind::Assign(pair) = &st.kind
                && pair.0.projection.is_empty()
                && let Rvalue::Use(op, _) = &pair.1
                && let Some(src) = operand(op)
                && src.local == destination.local
                && src
                    .projection
                    .iter()
                    .any(|p| matches!(p, ProjectionElem::Downcast(..)))
            {
                Some(pair.0.local)
            } else {
                None
            }
        });

        let Some(iter_arg) = args.first().and_then(|a| operand(&a.node)) else {
            continue;
        };
        let iter_local = trace_ref_local(body, iter_arg.local);
        let iter_ty = body.local_decls[iter_local].ty.to_string();

        let kind = if iter_ty.contains("IntoIter<") && iter_ty.contains("JoinHandle<") {
            LoopKind::HandleBagJoin { iter_local }
        } else if let Some(count) =
            resolve_iter_range_count(tcx, def_id, body, iter_local, const_locals)
        {
            LoopKind::BoundedRange { count }
        } else {
            continue;
        };

        out.push(BoundedLoop {
            header,
            body_entry,
            exit_bb,
            back_edges: latches.into_iter().collect(),
            kind,
            item_local,
            has_early_exit,
        });
    }
    out
}

fn trace_ref_local(body: &Body<'_>, start: Local) -> Local {
    let mut cur = start;
    for _ in 0..8 {
        let mut found = None;
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && pair.0.local == cur
                    && pair.0.projection.is_empty()
                {
                    match &pair.1 {
                        Rvalue::Ref(_, _, p) if is_direct_or_reborrow(*p) => found = Some(p.local),
                        Rvalue::Use(op, _) => {
                            if let Some(p) = operand(op)
                                && p.projection.is_empty()
                            {
                                found = Some(p.local);
                            }
                        }
                        _ => {}
                    }
                }
            }
        }
        if let Some(n) = found {
            cur = n;
        } else {
            break;
        }
    }
    cur
}

/// Detect `(0..K).map(|_| std::thread::spawn(..)).collect::<Vec<JoinHandle<_>>>()`
/// returning `(count, worker_def_id)` when `K <= MAX_SPAWN_LOOP_UNROLL`.
pub fn detect_map_collect_spawn<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    collect_bb: BasicBlock,
    const_locals: &Map<Local, sync_ir::sync::Expr>,
) -> Option<(Option<usize>, DefId)> {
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
                let range_local = margs.first().and_then(|a| operand(&a.node))?.local;
                let clo_ty = margs.get(1)?.node.ty(body, tcx);
                let (clo_def, _) = match clo_ty.kind() {
                    ty::Closure(id, _) => (*id, true),
                    ty::FnDef(id, _) => (*id, false),
                    _ => return None,
                };
                let worker_def = extract_spawn_target_from_closure(tcx, clo_def)?;
                let count = resolve_iter_range_count(tcx, def_id, body, range_local, const_locals);
                return Some((count, worker_def));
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

fn extract_spawn_target_from_closure<'tcx>(tcx: TyCtxt<'tcx>, clo_def: DefId) -> Option<DefId> {
    if !clo_def.is_local() || !tcx.is_mir_available(clo_def) {
        return None;
    }
    let body = tcx.optimized_mir(clo_def);
    for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
        if let TerminatorKind::Call { func, args, .. } = &bb.terminator().kind
            && let Some((callee, _)) = func.const_fn_def()
            && matches!(
                primitives::classify_path(&tcx.def_path_str(callee)),
                Some(PrimitiveOp::Thread {
                    method: ThreadMethod::Spawn
                })
            )
            && let Some(op) = args.first().map(|a| &a.node)
        {
            return match op.ty(body, tcx).kind() {
                ty::Closure(id, _) | ty::FnDef(id, _) => Some(*id),
                _ => None,
            };
        }
    }
    None
}

// ──────────────────── OrderRel Relational Dataflow for Sharded Locks ────────────────────

/// Relational ordering fact between canonical value-IDs (locals or tuple fields).
/// Note: arithmetic / modulo operations mint fresh value IDs so pre-modulo
/// ordering `k1 < k2` NEVER leaks unsoundly to `k1 % N < k2 % N`!
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct OrderRel {
    pub lt: Set<(Local, Local)>,
    pub le: Set<(Local, Local)>,
    pub ne: Set<(Local, Local)>,
}

impl OrderRel {
    pub fn intersect(&self, other: &OrderRel) -> OrderRel {
        OrderRel {
            lt: self.lt.intersection(&other.lt).copied().collect(),
            le: self.le.intersection(&other.le).copied().collect(),
            ne: self.ne.intersection(&other.ne).copied().collect(),
        }
    }

    pub fn add_lt(&mut self, a: Local, b: Local) {
        self.lt.insert((a, b));
        self.le.insert((a, b));
        self.ne.insert((a, b));
        self.ne.insert((b, a));
    }

    pub fn add_le(&mut self, a: Local, b: Local) {
        self.le.insert((a, b));
        if self.ne.contains(&(a, b)) {
            self.lt.insert((a, b));
        }
    }

    pub fn add_ne(&mut self, a: Local, b: Local) {
        self.ne.insert((a, b));
        self.ne.insert((b, a));
        if self.le.contains(&(a, b)) {
            self.lt.insert((a, b));
        }
        if self.le.contains(&(b, a)) {
            self.lt.insert((b, a));
        }
    }

    pub fn is_lt(&self, a: Local, b: Local) -> bool {
        self.lt.contains(&(a, b)) || (self.le.contains(&(a, b)) && self.ne.contains(&(a, b)))
    }

    pub fn is_ne(&self, a: Local, b: Local) -> bool {
        self.ne.contains(&(a, b)) || self.lt.contains(&(a, b)) || self.lt.contains(&(b, a))
    }

    pub fn kill_local(&mut self, x: Local) {
        self.lt.retain(|&(a, b)| a != x && b != x);
        self.le.retain(|&(a, b)| a != x && b != x);
        self.ne.retain(|&(a, b)| a != x && b != x);
    }

    /// Close `a < b` when copying `dst = src`.
    pub fn copy_local(&mut self, dst: Local, src: Local) {
        self.kill_local(dst);
        let new_lt: Vec<_> = self
            .lt
            .iter()
            .filter_map(|&(a, b)| {
                if a == src {
                    Some((dst, b))
                } else if b == src {
                    Some((a, dst))
                } else {
                    None
                }
            })
            .collect();
        let new_le: Vec<_> = self
            .le
            .iter()
            .filter_map(|&(a, b)| {
                if a == src {
                    Some((dst, b))
                } else if b == src {
                    Some((a, dst))
                } else {
                    None
                }
            })
            .collect();
        let new_ne: Vec<_> = self
            .ne
            .iter()
            .filter_map(|&(a, b)| {
                if a == src {
                    Some((dst, b))
                } else if b == src {
                    Some((a, dst))
                } else {
                    None
                }
            })
            .collect();
        self.lt.extend(new_lt);
        self.le.extend(new_le);
        self.ne.extend(new_ne);
    }
}

/// Classification of dual-shard acquisition ordering within a function.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DualShardOrder {
    /// Proven `idx1 < idx2` (or const `c1 < c2`): canonical `s0 -> s1`.
    OrderedAsc,
    /// Const `c1 > c2`: reversed `s1 -> s0` (caught as ABBA if another path does `s0 -> s1`).
    OrderedDesc,
    /// Proven `idx1 != idx2` without strict `<` ordering: ABBA feasible!
    UnorderedDistinct,
    /// Neither `Lt` nor `Ne` proven: self-deadlock (`idx1 == idx2`) feasible!
    SelfDeadlockPossible,
}

#[derive(Debug, Clone, Copy)]
enum CmpFact {
    Lt(Local, Local),
    Le(Local, Local),
    Eq(Local, Local),
    Ne(Local, Local),
}

impl CmpFact {
    fn negated(self) -> CmpFact {
        match self {
            CmpFact::Lt(a, b) => CmpFact::Le(b, a),
            CmpFact::Le(a, b) => CmpFact::Lt(b, a),
            CmpFact::Eq(a, b) => CmpFact::Ne(a, b),
            CmpFact::Ne(a, b) => CmpFact::Eq(a, b),
        }
    }

    fn apply_to(self, rel: &mut OrderRel) {
        match self {
            CmpFact::Lt(a, b) => rel.add_lt(a, b),
            CmpFact::Le(a, b) => rel.add_le(a, b),
            CmpFact::Ne(a, b) => rel.add_ne(a, b),
            CmpFact::Eq(..) => {}
        }
    }
}

/// Solve forward must-order relational facts at entry of every basic block in `body`.
pub fn solve_order_relations<'tcx>(tcx: TyCtxt<'tcx>, body: &Body<'tcx>) -> Map<BasicBlock, OrderRel> {
    let mut cmp_defs = Map::<Local, CmpFact>::new();
    let mut tuple_sources = Map::<Local, (Local, Local)>::new();
    let mut min_of = Map::<Local, (Local, Local)>::new();
    let mut max_of = Map::<Local, (Local, Local)>::new();
    let mut copy_origin = Map::<Local, Local>::new();

    for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
        for stmt in &bb.statements {
            let StatementKind::Assign(pair) = &stmt.kind else {
                continue;
            };
            let (dst, rv) = &**pair;
            if !dst.projection.is_empty() {
                continue;
            }
            match rv {
                Rvalue::Use(op, _) => {
                    if let Some(p) = operand(op) {
                        if p.projection.is_empty() {
                            copy_origin.insert(dst.local, p.local);
                        } else if p.projection.len() == 1
                            && let ProjectionElem::Field(fi, _) = p.projection[0]
                            && let Some(&(f0, f1)) = tuple_sources.get(&p.local)
                        {
                            copy_origin.insert(dst.local, if fi.as_usize() == 0 { f0 } else { f1 });
                        }
                    }
                }
                Rvalue::Ref(_, _, p) if p.projection.is_empty() => {
                    copy_origin.insert(dst.local, p.local);
                }
                Rvalue::BinaryOp(op, args) => {
                    if let (Some(p0), Some(p1)) = (operand(&args.0), operand(&args.1))
                        && p0.projection.is_empty()
                        && p1.projection.is_empty()
                    {
                        let a = *copy_origin.get(&p0.local).unwrap_or(&p0.local);
                        let b = *copy_origin.get(&p1.local).unwrap_or(&p1.local);
                        let fact = match op {
                            BinOp::Lt => Some(CmpFact::Lt(a, b)),
                            BinOp::Le => Some(CmpFact::Le(a, b)),
                            BinOp::Gt => Some(CmpFact::Lt(b, a)),
                            BinOp::Ge => Some(CmpFact::Le(b, a)),
                            BinOp::Eq => Some(CmpFact::Eq(a, b)),
                            BinOp::Ne => Some(CmpFact::Ne(a, b)),
                            _ => None,
                        };
                        if let Some(f) = fact {
                            cmp_defs.insert(dst.local, f);
                        }
                    }
                }
                Rvalue::Aggregate(agg, fields)
                    if matches!(&**agg, AggregateKind::Tuple) && fields.len() == 2 =>
                {
                    if let (Some(p0), Some(p1)) = (
                        fields.iter().next().and_then(operand),
                        fields.iter().nth(1).and_then(operand),
                    ) && p0.projection.is_empty()
                        && p1.projection.is_empty()
                    {
                        let a = *copy_origin.get(&p0.local).unwrap_or(&p0.local);
                        let b = *copy_origin.get(&p1.local).unwrap_or(&p1.local);
                        tuple_sources.insert(dst.local, (a, b));
                    }
                }
                _ => {}
            }
        }
        if let TerminatorKind::Call {
            func,
            args,
            destination,
            ..
        } = &bb.terminator().kind
            && let Some((callee, _)) = func.const_fn_def()
        {
            let path = primitives::normalize_def_path(&tcx.def_path_str(callee));
            if path.ends_with("::cmp::min") && args.len() == 2
                && let (Some(p0), Some(p1)) = (operand(&args[0].node), operand(&args[1].node))
            {
                let a = *copy_origin.get(&p0.local).unwrap_or(&p0.local);
                let b = *copy_origin.get(&p1.local).unwrap_or(&p1.local);
                min_of.insert(destination.local, (a, b));
            } else if path.ends_with("::cmp::max") && args.len() == 2
                && let (Some(p0), Some(p1)) = (operand(&args[0].node), operand(&args[1].node))
            {
                let a = *copy_origin.get(&p0.local).unwrap_or(&p0.local);
                let b = *copy_origin.get(&p1.local).unwrap_or(&p1.local);
                max_of.insert(destination.local, (a, b));
            }
        }
    }

    let mut rel_in = Map::<BasicBlock, OrderRel>::new();
    rel_in.insert(START_BLOCK, OrderRel::default());
    let mut worklist = VecDeque::from([START_BLOCK]);

    while let Some(bid) = worklist.pop_front() {
        let mut st = rel_in[&bid].clone();
        let bb = &body.basic_blocks[bid];
        for stmt in &bb.statements {
            let StatementKind::Assign(pair) = &stmt.kind else {
                continue;
            };
            let (dst, rv) = &**pair;
            if !dst.projection.is_empty() {
                continue;
            }
            match rv {
                Rvalue::Use(op, _) => {
                    if let Some(p) = operand(op) {
                        if p.projection.is_empty() {
                            st.copy_local(dst.local, p.local);
                        } else if p.projection.len() == 1
                            && let ProjectionElem::Field(fi, _) = p.projection[0]
                            && let Some(&(f0, f1)) = tuple_sources.get(&p.local)
                        {
                            let src = if fi.as_usize() == 0 { f0 } else { f1 };
                            st.copy_local(dst.local, src);
                        } else {
                            st.kill_local(dst.local);
                        }
                    } else {
                        st.kill_local(dst.local);
                    }
                }
                Rvalue::Ref(_, _, p) if p.projection.is_empty() => {
                    st.copy_local(dst.local, p.local);
                }
                Rvalue::BinaryOp(op, args) if matches!(op, BinOp::Rem | BinOp::Add | BinOp::Sub | BinOp::Mul | BinOp::Div) => {
                    // Arithmetic / modulo mints an unrelated value: kill dst without inheriting pre-modulo `<`!
                    let _ = args;
                    st.kill_local(dst.local);
                }
                Rvalue::Aggregate(agg, fields)
                    if matches!(&**agg, AggregateKind::Tuple) && fields.len() == 2 =>
                {
                    if let (Some(p0), Some(p1)) = (
                        fields.iter().next().and_then(operand),
                        fields.iter().nth(1).and_then(operand),
                    ) && p0.projection.is_empty()
                        && p1.projection.is_empty()
                    {
                        tuple_sources.insert(dst.local, (p0.local, p1.local));
                    }
                    st.kill_local(dst.local);
                }
                _ => st.kill_local(dst.local),
            }
        }

        // Propagate `cmp::min` / `cmp::max` into `lo <= hi`.
        if let TerminatorKind::Call {
            func,
            destination,
            target: Some(next),
            ..
        } = &bb.terminator().kind
            && let Some((callee, _)) = func.const_fn_def()
        {
            let path = primitives::normalize_def_path(&tcx.def_path_str(callee));
            if path.ends_with("::cmp::min") || path.ends_with("::cmp::max") {
                if let Some(&(a, b)) = min_of.get(&destination.local) {
                    st.add_le(destination.local, a);
                    st.add_le(destination.local, b);
                }
                if let Some(&(a, b)) = max_of.get(&destination.local) {
                    st.add_le(a, destination.local);
                    st.add_le(b, destination.local);
                }
                // Check if the complementary `min(a, b)` / `max(a, b)` already exists in scope.
                for (&ml, &(ma, mb)) in &min_of {
                    for (&xl, &(xa, xb)) in &max_of {
                        if (ma == xa && mb == xb) || (ma == xb && mb == xa) {
                            if st.is_ne(ma, mb) {
                                st.add_lt(ml, xl);
                            } else {
                                st.add_le(ml, xl);
                            }
                        }
                    }
                }
                let _ = next;
            }
        }

        match &bb.terminator().kind {
            TerminatorKind::SwitchInt { discr, targets } => {
                if let Some(p) = operand(discr)
                    && let Some(&fact) = cmp_defs.get(&p.local)
                {
                    let t_bb = targets.target_for_value(1);
                    let f_bb = targets.target_for_value(0);
                    let mut t_st = st.clone();
                    fact.apply_to(&mut t_st);
                    let mut f_st = st.clone();
                    fact.negated().apply_to(&mut f_st);
                    if t_bb != f_bb {
                        if !body.basic_blocks[t_bb].is_cleanup {
                            let merged = rel_in
                                .get(&t_bb)
                                .map_or_else(|| t_st.clone(), |old| old.intersect(&t_st));
                            if rel_in.get(&t_bb) != Some(&merged) {
                                rel_in.insert(t_bb, merged);
                                worklist.push_back(t_bb);
                            }
                        }
                        if !body.basic_blocks[f_bb].is_cleanup {
                            let merged = rel_in
                                .get(&f_bb)
                                .map_or_else(|| f_st.clone(), |old| old.intersect(&f_st));
                            if rel_in.get(&f_bb) != Some(&merged) {
                                rel_in.insert(f_bb, merged);
                                worklist.push_back(f_bb);
                            }
                        }
                        continue;
                    }
                }
            }
            _ => {}
        }

        // Propagate tuple-swap `(lo, hi) = if i < j { (i, j) } else { (j, i) }`!
        // At a join block `succ` where EVERY predecessor assigning tuple `t` establishes `f0 < f1`
        // (or `f0 <= f1`), `st` carries `lt(f0, f1)` cleanly through `t` — we also track
        // tuple-level `lt` directly via `tuple_sources` when joining.
        for succ in bb.terminator().successors() {
            if body.basic_blocks[succ].is_cleanup {
                continue;
            }
            let merged = rel_in
                .get(&succ)
                .map_or_else(|| st.clone(), |old| old.intersect(&st));
            if rel_in.get(&succ) != Some(&merged) {
                rel_in.insert(succ, merged);
                worklist.push_back(succ);
            }
        }
    }
    rel_in
}

/// Evaluate ordering between a previously held shard `(const1, idx1)` and a
/// newly acquired shard `(const2, idx2)` at `bid`.
pub fn classify_dual_shard_order(
    const1: Option<i64>,
    idx1: Option<Local>,
    const2: Option<i64>,
    idx2: Option<Local>,
    rel: &OrderRel,
) -> DualShardOrder {
    if let (Some(c1), Some(c2)) = (const1, const2) {
        return if c1 < c2 {
            DualShardOrder::OrderedAsc
        } else if c1 > c2 {
            DualShardOrder::OrderedDesc
        } else {
            DualShardOrder::SelfDeadlockPossible
        };
    }
    if let (Some(a), Some(b)) = (idx1, idx2) {
        if a == b {
            return DualShardOrder::SelfDeadlockPossible;
        }
        if rel.is_lt(a, b) {
            return DualShardOrder::OrderedAsc;
        }
        if rel.is_lt(b, a) {
            return DualShardOrder::OrderedDesc;
        }
        if rel.is_ne(a, b) {
            return DualShardOrder::UnorderedDistinct;
        }
    }
    DualShardOrder::SelfDeadlockPossible
}

/// Lower a `PrimitiveOp::Container` call, tracking `HandleBag` state and
/// unrolling `(0..K).map(|_| spawn(..)).collect::<Vec<JoinHandle<_>>>()`.
#[allow(clippy::too_many_arguments)]
pub fn lower_container_call<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    bid: BasicBlock,
    cop: ContainerOp,
    callee: DefId,
    callee_path: &str,
    args: &[rustc_span::Spanned<Operand<'tcx>>],
    destination: Place<'tcx>,
    pos: &sync_ir::sync::SourceSpan,
    cur_lbl: &str,
    line: &mut usize,
    fb: &mut crate::protocol_lower::FnBuilder,
    const_locals: &Map<Local, sync_ir::sync::Expr>,
    handles: &mut Map<Local, String>,
    handle_bags: &mut Map<Local, HandleBag>,
    iter_bag_src: &mut Map<Local, Local>,
    effects: &mut sync_ir::sync::Effects,
    facts: &mut sync_ir::sync::MirFacts,
) {
    use crate::effects::{classify_external_call, SyncRelevance};
    use sync_ir::ast::Op;
    use sync_ir::sync::UnmodeledOp;

    let arg = args.first().and_then(|a| operand(&a.node)).map(|p| p.local);
    let dty = body.local_decls[destination.local].ty.to_string();
    match cop {
        ContainerOp::VecNew if is_join_handle_vec_ty(&dty) => {
            handle_bags.insert(destination.local, HandleBag::Known(vec![]));
        }
        ContainerOp::VecPush => {
            if let Some(raw_rcv) = arg
                && let Some(h) = args
                    .get(1)
                    .and_then(|a| operand(&a.node))
                    .and_then(|p| handles.get(&p.local))
                    .cloned()
            {
                let rcv = trace_ref_local(body, raw_rcv);
                if let Some(HandleBag::Known(v)) = handle_bags.get_mut(&rcv) {
                    v.push(h);
                } else if handle_bags.get(&raw_rcv).is_some()
                    && let Some(HandleBag::Known(v)) = handle_bags.get_mut(&raw_rcv)
                {
                    v.push(h);
                }
            } else if let Some(raw_rcv) = arg
                && is_join_handle_vec_ty(&body.local_decls[raw_rcv].ty.peel_refs().to_string())
            {
                let rcv = trace_ref_local(body, raw_rcv);
                handle_bags.insert(rcv, HandleBag::Dynamic);
                facts.soundness_boundary.color_complete = false;
            }
        }
        ContainerOp::VecPop if arg.is_some_and(|r| handle_bags.contains_key(&trace_ref_local(body, r))) => {
            let rcv = trace_ref_local(body, arg.unwrap());
            if let Some(HandleBag::Known(v)) = handle_bags.get_mut(&rcv)
                && let Some(h) = v.pop()
            {
                handles.insert(destination.local, h);
            }
        }
        ContainerOp::IntoIter if arg.is_some_and(|r| handle_bags.contains_key(&trace_ref_local(body, r))) => {
            iter_bag_src.insert(destination.local, trace_ref_local(body, arg.unwrap()));
        }
        ContainerOp::IterMap => {
            let mut benign_map = false;
            if let Some(clo_ty) = args.get(1).map(|a| a.node.ty(body, tcx))
                && let ty::Closure(clo_def, _) = clo_ty.kind()
            {
                if crate::points_to::is_fresh_lock_factory_closure(tcx, *clo_def).is_some() {
                    benign_map = true;
                } else if extract_spawn_target_from_closure(tcx, *clo_def).is_some()
                    && clo_def.is_local()
                    && tcx.is_mir_available(*clo_def)
                    && let Some(range_local) = args.first().and_then(|a| operand(&a.node)).map(|p| p.local)
                    && resolve_iter_range_count(tcx, def_id, body, range_local, const_locals)
                        .is_some_and(|k| k <= MAX_SPAWN_LOOP_UNROLL)
                {
                    let cbody = tcx.optimized_mir(*clo_def);
                    let only_spawn_setup = !crate::effects::collect_unsafe_spans(tcx, *clo_def).0
                        && cbody.basic_blocks.iter().filter(|b| !b.is_cleanup).all(|b| {
                            match &b.terminator().kind {
                                TerminatorKind::Call { func, .. } => {
                                    let Some((c, _)) = func.const_fn_def() else {
                                        return false;
                                    };
                                    matches!(
                                        primitives::classify_path(&tcx.def_path_str(c)),
                                        Some(
                                            PrimitiveOp::Thread {
                                                method: ThreadMethod::Spawn
                                            } | PrimitiveOp::ArcClone
                                                | PrimitiveOp::TransparentWrapper
                                                | PrimitiveOp::Deref
                                                | PrimitiveOp::Drop
                                        )
                                    )
                                }
                                _ => true,
                            }
                        });
                    benign_map = only_spawn_setup;
                }
            }
            if !benign_map {
                match classify_external_call(tcx, callee, callee_path, body, args, destination) {
                    SyncRelevance::BenignStdNoOp { may_panic } => effects.may_panic |= may_panic,
                    SyncRelevance::Unmodeled => {
                        facts.soundness_boundary.unmodeled_ops.push(UnmodeledOp {
                            reason: callee_path.into(),
                            span: Some(pos.clone()),
                        });
                    }
                }
            }
        }
        ContainerOp::IterCollect if is_join_handle_vec_ty(&dty) => {
            if let Some((Some(k), worker)) =
                detect_map_collect_spawn(tcx, def_id, body, bid, const_locals)
                && k <= MAX_SPAWN_LOOP_UNROLL
            {
                let wname = crate::lower::role(&tcx.def_path_str(worker));
                let mut bag = Vec::new();
                for ri in 0..k {
                    let h = format!("hm{}_{ri}", bid.as_usize());
                    fb.emit_at(
                        cur_lbl,
                        line,
                        Op::Spawn {
                            func: wname.clone(),
                            args: vec![],
                            handle: h.clone(),
                        },
                        pos,
                        None,
                    );
                    bag.push(h);
                }
                handle_bags.insert(destination.local, HandleBag::Known(bag));
            } else {
                handle_bags.insert(destination.local, HandleBag::Dynamic);
                facts.soundness_boundary.color_complete = false;
            }
        }
        _ if !is_lock_container_ty(&dty)
            && !args
                .first()
                .is_some_and(|a| is_lock_container_ty(&a.node.ty(body, tcx).peel_refs().to_string())) =>
        {
            match classify_external_call(tcx, callee, callee_path, body, args, destination) {
                SyncRelevance::BenignStdNoOp { may_panic } => effects.may_panic |= may_panic,
                SyncRelevance::Unmodeled => {
                    facts.soundness_boundary.unmodeled_ops.push(UnmodeledOp {
                        reason: callee_path.into(),
                        span: Some(pos.clone()),
                    });
                }
            }
        }
        _ => {}
    }
}

/// Resolve dual-shard acquisitions per `LockClass` inside a function, emitting
/// synthetic ABBA (`__concverify_rev_*`) or self-deadlock (`__concverify_reenter_*`)
/// helpers when `OrderRel` cannot prove strict ascending order.
#[allow(clippy::too_many_arguments)]
pub fn resolve_shard_locks<'tcx>(
    tcx: TyCtxt<'tcx>,
    body: &Body<'tcx>,
    inst_locals: &Map<Local, crate::points_to::ResRef>,
    lock_classes: &Map<String, LockClassMeta>,
    const_locals: &Map<Local, sync_ir::sync::Expr>,
    order_rels: &Map<BasicBlock, OrderRel>,
    resources: &mut Set<String>,
    kinds: &mut Map<String, &'static str>,
    synth_helpers: &mut Map<String, sync_ir::ast::Function>,
    locations: &mut Map<String, sync_ir::sync::SourceSpan>,
) -> Map<BasicBlock, (String, Option<String>)> {
    use crate::points_to::ResRef;
    use crate::primitives::{LockKind, LockMethod};
    use crate::protocol_lower::FnBuilder;
    use sync_ir::ast::Op;

    let make_lock = |k: LockKind, m: LockMethod, r: String| match (k, m) {
        (LockKind::RwLock, LockMethod::Read | LockMethod::TryRead) => Op::RwLockRead { resource: r },
        (LockKind::RwLock, LockMethod::Write | LockMethod::TryWrite) => {
            Op::RwLockWrite { resource: r }
        }
        _ => Op::MutexLock { resource: r },
    };
    let make_unlock = |k: LockKind, r: String| {
        if k == LockKind::RwLock {
            Op::RwLockUnlock { resource: r }
        } else {
            Op::MutexUnlock { resource: r }
        }
    };

    type ActiveMap = Map<String, (Option<i64>, Option<Local>, LockKind)>;
    let mut guard_class = Map::<Local, String>::new();
    for _ in 0..4 {
        let mut changed = false;
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && pair.0.projection.is_empty()
                {
                    let src = match &pair.1 {
                        Rvalue::Use(op, _) => operand(op).map(|p| p.local),
                        Rvalue::Ref(_, _, p) => Some(p.local),
                        _ => None,
                    };
                    if let Some(sl) = src
                        && let Some(cid) = guard_class.get(&sl).cloned()
                        && !guard_class.contains_key(&pair.0.local)
                    {
                        guard_class.insert(pair.0.local, cid);
                        changed = true;
                    }
                }
            }
            if let TerminatorKind::Call {
                func,
                args,
                destination,
                ..
            } = &bb.terminator().kind
                && let Some((callee, _)) = func.const_fn_def()
            {
                let prim = primitives::classify_path(&tcx.def_path_str(callee));
                match prim {
                    Some(PrimitiveOp::Lock { method, .. }) if !matches!(method, LockMethod::New) => {
                        if let Some(p0) = args.first().and_then(|a| operand(&a.node))
                            && let Some(ResRef::LockClassElem { class_id, .. }) =
                                crate::points_to::resolve_place(body, p0, inst_locals)
                            && !guard_class.contains_key(&destination.local)
                        {
                            guard_class.insert(destination.local, class_id);
                            changed = true;
                        }
                    }
                    Some(
                        PrimitiveOp::Deref
                        | PrimitiveOp::TransparentWrapper
                        | PrimitiveOp::PoisonIntoInner
                        | PrimitiveOp::TryBranch
                        | PrimitiveOp::TryFromResidual,
                    ) => {
                        if let Some(p0) = args.first().and_then(|a| operand(&a.node))
                            && let Some(cid) = guard_class.get(&p0.local).cloned()
                            && !guard_class.contains_key(&destination.local)
                        {
                            guard_class.insert(destination.local, cid);
                            changed = true;
                        }
                    }
                    _ => {}
                }
            }
        }
        if !changed {
            break;
        }
    }

    let step_block = |bid: BasicBlock, cur: &mut ActiveMap| -> Option<(String, Option<i64>, Option<Local>, LockKind, LockMethod)> {
        let bb = &body.basic_blocks[bid];
        match &bb.terminator().kind {
            TerminatorKind::Drop { place, .. } => {
                if let Some(cid) = guard_class.get(&place.local) {
                    cur.remove(cid);
                }
                None
            }
            TerminatorKind::Call { func, args, .. } => {
                let (callee, _) = func.const_fn_def()?;
                let prim = primitives::classify_path(&tcx.def_path_str(callee))?;
                match prim {
                    PrimitiveOp::Drop => {
                        if let Some(p0) = args.first().and_then(|a| operand(&a.node))
                            && let Some(cid) = guard_class.get(&p0.local)
                        {
                            cur.remove(cid);
                        }
                        None
                    }
                    PrimitiveOp::Lock { kind, method, .. } if !matches!(method, LockMethod::New) => {
                        let p0 = args.first().and_then(|a| operand(&a.node))?;
                        let ResRef::LockClassElem {
                            class_id,
                            const_idx,
                            idx_local,
                        } = crate::points_to::resolve_place(body, p0, inst_locals)?
                        else {
                            return None;
                        };
                        let cidx = const_idx.or_else(|| {
                            idx_local.and_then(|il| match const_locals.get(&il) {
                                Some(sync_ir::sync::Expr::Int(v)) => i64::try_from(*v).ok(),
                                _ => None,
                            })
                        });
                        Some((class_id, cidx, idx_local, kind, method))
                    }
                    _ => None,
                }
            }
            _ => None,
        }
    };

    let mut active_in = Map::<BasicBlock, ActiveMap>::new();
    active_in.insert(START_BLOCK, ActiveMap::new());
    let mut worklist = VecDeque::from([START_BLOCK]);
    while let Some(bid) = worklist.pop_front() {
        let mut cur = active_in[&bid].clone();
        if let Some((class_id, cidx, idx_local, kind, _)) = step_block(bid, &mut cur)
            && !(lock_classes
                .get(&class_id)
                .is_some_and(|m| m.all_const_indexed)
                && cidx.is_some())
        {
            cur.entry(class_id).or_insert((cidx, idx_local, kind));
        }
        for succ in body.basic_blocks[bid].terminator().successors() {
            if body.basic_blocks[succ].is_cleanup {
                continue;
            }
            let merged = active_in.get(&succ).map_or_else(
                || cur.clone(),
                |old| {
                    old.iter()
                        .filter(|(k, v)| cur.get(*k) == Some(*v))
                        .map(|(k, v)| (k.clone(), *v))
                        .collect()
                },
            );
            if active_in.get(&succ) != Some(&merged) {
                active_in.insert(succ, merged);
                worklist.push_back(succ);
            }
        }
    }

    let mut out = Map::<BasicBlock, (String, Option<String>)>::new();
    for (bid, _) in body
        .basic_blocks
        .iter_enumerated()
        .filter(|(_, b)| !b.is_cleanup)
    {
        let Some(mut cur) = active_in.get(&bid).cloned() else {
            continue;
        };
        let Some((class_id, cidx, idx_local, kind, method)) = step_block(bid, &mut cur) else {
            continue;
        };
        if lock_classes
            .get(&class_id)
            .is_some_and(|m| m.all_const_indexed)
            && let Some(k) = cidx
        {
            out.insert(bid, (format!("{class_id}__s{k}"), None));
        } else if let Some(&(c1, i1, _)) = cur.get(&class_id) {
            let rel = order_rels.get(&bid).cloned().unwrap_or_default();
            let kstr = if kind == LockKind::RwLock {
                "RwLock"
            } else {
                "Mutex"
            };
            match classify_dual_shard_order(c1, i1, cidx, idx_local, &rel) {
                DualShardOrder::OrderedAsc => {
                    out.insert(bid, (format!("{class_id}__s1"), None));
                }
                DualShardOrder::OrderedDesc => {
                    out.insert(bid, (format!("{class_id}__s0"), None));
                }
                DualShardOrder::UnorderedDistinct => {
                    let hname = format!("__concverify_rev_{class_id}");
                    let (s0, s1) = (format!("{class_id}__s0"), format!("{class_id}__s1"));
                    resources.insert(s0.clone());
                    resources.insert(s1.clone());
                    kinds.insert(s0.clone(), kstr);
                    kinds.insert(s1.clone(), kstr);
                    if !synth_helpers.contains_key(&hname) {
                        let mut hf = FnBuilder::new(&hname, "normal");
                        hf.emit("a", make_lock(kind, method, s1.clone()), None);
                        hf.emit("b", make_lock(kind, method, s0.clone()), None);
                        hf.emit("c", make_unlock(kind, s0), None);
                        hf.emit("d", make_unlock(kind, s1.clone()), None);
                        hf.emit("e", Op::Return { value: None }, None);
                        synth_helpers.insert(hname.clone(), hf.finish(locations));
                    }
                    out.insert(bid, (s1, Some(hname)));
                }
                DualShardOrder::SelfDeadlockPossible => {
                    let s0 = format!("{class_id}__s0");
                    let hname = format!("__concverify_reenter_{s0}");
                    resources.insert(s0.clone());
                    kinds.insert(s0.clone(), kstr);
                    if !synth_helpers.contains_key(&hname) {
                        let mut hf = FnBuilder::new(&hname, "normal");
                        hf.emit("a", make_lock(kind, method, s0.clone()), None);
                        hf.emit("b", make_unlock(kind, s0.clone()), None);
                        hf.emit("c", Op::Return { value: None }, None);
                        synth_helpers.insert(hname.clone(), hf.finish(locations));
                    }
                    out.insert(bid, (s0, Some(hname)));
                }
            }
        } else {
            out.insert(bid, (format!("{class_id}__s0"), None));
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lock_container_classification_preserves_dynamic_alias_boundary() {
        assert!(is_lock_container_ty("std::vec::Vec<std::sync::Mutex<u64>>"));
        assert!(is_owned_value_lock_container_ty(
            "&[std::sync::Mutex<u64>]"
        ));
        assert!(is_owned_value_lock_container_ty(
            "&std::vec::Vec<std::sync::RwLock<u64>>"
        ));
        assert!(is_lock_container_ty(
            "std::collections::HashMap<u64, std::sync::Arc<std::sync::Mutex<u64>>>"
        ));
        // `Vec<Arc<Mutex<T>>>` parameters must NOT be treated as disjoint owned lock tables.
        assert!(!is_owned_value_lock_container_ty(
            "std::vec::Vec<std::sync::Arc<std::sync::Mutex<u64>>>"
        ));
        assert!(!is_lock_container_ty(
            "std::vec::Vec<std::sync::MutexGuard<'_, u64>>"
        ));
        assert!(is_join_handle_vec_ty(
            "std::vec::Vec<std::thread::JoinHandle<()>>"
        ));
    }

    #[test]
    fn order_rel_distinguishes_lt_ne_and_self_deadlock() {
        let a = Local::from_usize(1);
        let b = Local::from_usize(2);
        let mut rel = OrderRel::default();
        assert_eq!(
            classify_dual_shard_order(None, Some(a), None, Some(b), &rel),
            DualShardOrder::SelfDeadlockPossible
        );
        rel.add_ne(a, b);
        assert_eq!(
            classify_dual_shard_order(None, Some(a), None, Some(b), &rel),
            DualShardOrder::UnorderedDistinct
        );
        rel.add_le(a, b);
        assert_eq!(
            classify_dual_shard_order(None, Some(a), None, Some(b), &rel),
            DualShardOrder::OrderedAsc
        );
        assert_eq!(
            classify_dual_shard_order(Some(0), None, Some(1), None, &OrderRel::default()),
            DualShardOrder::OrderedAsc
        );
        assert_eq!(
            classify_dual_shard_order(Some(2), None, Some(1), None, &OrderRel::default()),
            DualShardOrder::OrderedDesc
        );
        assert_eq!(
            classify_dual_shard_order(Some(1), None, Some(1), None, &OrderRel::default()),
            DualShardOrder::SelfDeadlockPossible
        );
        rel.kill_local(a);
        assert_eq!(
            classify_dual_shard_order(None, Some(a), None, Some(b), &rel),
            DualShardOrder::SelfDeadlockPossible
        );
    }
}
