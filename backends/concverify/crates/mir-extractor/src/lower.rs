use super::*;
use crate::points_to::{self, ResRef, SyncKind};
use crate::primitives::{
    self, AtomicMethod, BarrierMethod, ChannelMethod, CondvarMethod, LockKind, LockMethod,
    PrimitiveOp, SemaphoreMethod, ThreadMethod,
};
use rustc_middle::ty;
use serde_json::{Value, json};
use std::collections::{BTreeMap as Map, BTreeSet as Set};
use sync_ir::sync::*;

fn unsupported(f: &mut MirFacts, reason: &str, pos: &SourceSpan) {
    f.soundness_boundary.unmodeled_ops.push(UnmodeledOp {
        reason: reason.into(),
        span: Some(pos.clone()),
    })
}

pub(crate) fn operand<'a>(op: &Operand<'a>) -> Option<Place<'a>> {
    match op {
        Operand::Move(p) | Operand::Copy(p) => Some(*p),
        _ => None,
    }
}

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

struct Safety(Vec<rustc_span::Span>);
impl<'v> rustc_hir::intravisit::Visitor<'v> for Safety {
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

fn field_name<'tcx>(body: &Body<'tcx>, p: Place<'tcx>) -> Option<String> {
    let mut ty = body.local_decls[p.local].ty;
    let mut path = vec![];
    for elem in p.projection.iter() {
        match elem {
            ProjectionElem::Deref => ty = ty.builtin_deref(true)?,
            ProjectionElem::Field(i, t) => {
                if let Some(adt) = ty.ty_adt_def()
                    && adt.is_struct()
                {
                    path.push(adt.non_enum_variant().fields.get(i)?.name.to_string())
                } else if matches!(ty.kind(), ty::Tuple(_)) {
                    path.push(i.as_usize().to_string())
                }
                ty = t;
            }
            _ => return None,
        }
    }
    (!path.is_empty()).then(|| path.join("_"))
}

fn constant(op: &Operand<'_>) -> Option<i64> {
    let Operand::Constant(c) = op else {
        return None;
    };
    let value = c.const_.try_to_scalar_int()?;
    value.to_bits(value.size()).try_into().ok()
}

pub(crate) fn is_scalar_ty(ty: rustc_middle::ty::Ty<'_>) -> bool {
    ty.is_bool() || ty.is_integral()
}

pub(crate) fn const_expr<'tcx>(
    tcx: TyCtxt<'tcx>,
    body: &Body<'tcx>,
    op: &Operand<'tcx>,
) -> Option<Expr> {
    let Operand::Constant(c) = op else {
        return None;
    };
    let v = c.const_.try_to_scalar_int()?;
    let ty = op.ty(body, tcx);
    if ty.is_bool() {
        return Some(Expr::Bool(v.to_bits(v.size()) != 0));
    }
    if !ty.is_integral() {
        return None;
    }
    let raw = v.to_bits(v.size());
    let value = if ty.is_signed() {
        let shift = 128 - v.size().bits();
        ((raw << shift) as i128) >> shift
    } else {
        raw.try_into().ok()?
    };
    Some(Expr::Int(value))
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum ConstValue {
    Scalar(Expr),
    Struct(String, Map<String, Expr>, bool),
}

fn eval_pure_constructor<'tcx>(
    tcx: TyCtxt<'tcx>,
    callee: rustc_hir::def_id::DefId,
    arg_vals: &[ConstValue],
    depth: usize,
) -> Option<ConstValue> {
    if depth >= 3 || !callee.is_local() {
        return None;
    }
    if !matches!(
        tcx.def_kind(callee),
        rustc_hir::def::DefKind::Fn | rustc_hir::def::DefKind::AssocFn
    ) {
        return None;
    }
    if tcx.fn_sig(callee).skip_binder().safety().is_unsafe() {
        return None;
    }
    if let Some(lid) = callee.as_local()
        && let Some(hir) = tcx.hir_maybe_body_owned_by(lid)
    {
        use rustc_hir::intravisit::Visitor;
        let mut s = Safety(vec![]);
        s.visit_body(hir);
        if !s.0.is_empty() {
            return None;
        }
    }
    let body = tcx.optimized_mir(callee);
    if body.local_decls.iter().any(|d| {
        let t = d.ty.to_string();
        t.contains("*mut ") || t.contains("*const ")
    }) {
        return None;
    }
    if arg_vals.len() != body.arg_count {
        return None;
    }
    let mut env = Map::<Local, ConstValue>::new();
    for (i, v) in arg_vals.iter().enumerate() {
        env.insert(Local::from_usize(i + 1), v.clone());
    }
    let resolve_op = |op: &Operand<'tcx>, env: &Map<Local, ConstValue>| -> Option<ConstValue> {
        if let Some(e) = const_expr(tcx, body, op) {
            return Some(ConstValue::Scalar(e));
        }
        let p = operand(op)?;
        if p.projection.is_empty() {
            return env.get(&p.local).cloned();
        }
        None
    };
    let mut overflow_flags = Map::<Local, bool>::new();
    let mut cur = START_BLOCK;
    let mut visited = Set::new();
    for _ in 0..64 {
        if !visited.insert(cur) {
            return None;
        }
        let bb = &body.basic_blocks[cur];
        for stmt in &bb.statements {
            let StatementKind::Assign(pair) = &stmt.kind else {
                continue;
            };
            let (dst, rv) = &**pair;
            if !dst.projection.is_empty() {
                return None;
            }
            match rv {
                Rvalue::Use(op, _) => {
                    if let Some(v) = resolve_op(op, &env) {
                        env.insert(dst.local, v);
                    }
                }
                Rvalue::UnaryOp(UnOp::Neg, op) => {
                    if let Some(ConstValue::Scalar(Expr::Int(v))) = resolve_op(op, &env) {
                        let neg = v.checked_neg()?;
                        env.insert(dst.local, ConstValue::Scalar(Expr::Int(neg)));
                    } else {
                        return None;
                    }
                }
                Rvalue::UnaryOp(UnOp::Not, op) => {
                    if let Some(ConstValue::Scalar(Expr::Bool(b))) = resolve_op(op, &env) {
                        env.insert(dst.local, ConstValue::Scalar(Expr::Bool(!b)));
                    } else {
                        return None;
                    }
                }
                Rvalue::BinaryOp(op, args) => {
                    let a = resolve_op(&args.0, &env)?;
                    let b = resolve_op(&args.1, &env)?;
                    match (a, b) {
                        (
                            ConstValue::Scalar(Expr::Int(x)),
                            ConstValue::Scalar(Expr::Int(y)),
                        ) => match op {
                            BinOp::AddWithOverflow | BinOp::Add => {
                                let (r, ov) = x.overflowing_add(y);
                                env.insert(dst.local, ConstValue::Scalar(Expr::Int(r)));
                                overflow_flags.insert(dst.local, ov);
                            }
                            BinOp::SubWithOverflow | BinOp::Sub => {
                                let (r, ov) = x.overflowing_sub(y);
                                env.insert(dst.local, ConstValue::Scalar(Expr::Int(r)));
                                overflow_flags.insert(dst.local, ov);
                            }
                            BinOp::MulWithOverflow | BinOp::Mul => {
                                let (r, ov) = x.overflowing_mul(y);
                                env.insert(dst.local, ConstValue::Scalar(Expr::Int(r)));
                                overflow_flags.insert(dst.local, ov);
                            }
                            BinOp::Eq => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x == y)));
                            }
                            BinOp::Ne => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x != y)));
                            }
                            BinOp::Lt => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x < y)));
                            }
                            BinOp::Le => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x <= y)));
                            }
                            BinOp::Gt => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x > y)));
                            }
                            BinOp::Ge => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x >= y)));
                            }
                            _ => return None,
                        },
                        (
                            ConstValue::Scalar(Expr::Bool(x)),
                            ConstValue::Scalar(Expr::Bool(y)),
                        ) => match op {
                            BinOp::Eq => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x == y)));
                            }
                            BinOp::Ne => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x != y)));
                            }
                            BinOp::BitAnd => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x && y)));
                            }
                            BinOp::BitOr => {
                                env.insert(dst.local, ConstValue::Scalar(Expr::Bool(x || y)));
                            }
                            _ => return None,
                        },
                        _ => return None,
                    }
                }
                Rvalue::Aggregate(k, fields) => {
                    if let AggregateKind::Adt(id, ..) = &**k
                        && tcx.adt_def(*id).is_struct()
                    {
                        let adt = tcx.adt_def(*id);
                        let sname = tcx.item_name(*id).to_string();
                        let mut vals = Map::new();
                        let mut complete = true;
                        for (f, fv) in adt.non_enum_variant().fields.iter().zip(fields.iter()) {
                            let fty = fv.ty(body, tcx);
                            if is_scalar_ty(fty) {
                                if let Some(ConstValue::Scalar(e)) = resolve_op(fv, &env) {
                                    vals.insert(f.name.to_string(), e);
                                } else {
                                    complete = false;
                                }
                            }
                        }
                        env.insert(dst.local, ConstValue::Struct(sname, vals, complete));
                    } else {
                        return None;
                    }
                }
                Rvalue::Ref(..) | Rvalue::RawPtr(..) => return None,
                _ => return None,
            }
        }
        cur = match &bb.terminator().kind {
            TerminatorKind::Goto { target, .. } => *target,
            TerminatorKind::Return => return env.get(&RETURN_PLACE).cloned(),
            TerminatorKind::Assert {
                target,
                cond,
                expected,
                ..
            } => {
                let p = operand(cond)?;
                let ok = if !p.projection.is_empty() {
                    let ov = overflow_flags.get(&p.local).copied().unwrap_or(false);
                    ov == *expected
                } else if let Some(ConstValue::Scalar(Expr::Bool(b))) = env.get(&p.local) {
                    *b == *expected
                } else {
                    return None;
                };
                if ok { *target } else { return None }
            }
            TerminatorKind::SwitchInt { discr, targets } => {
                let v = match resolve_op(discr, &env)? {
                    ConstValue::Scalar(Expr::Bool(b)) => u128::from(b),
                    ConstValue::Scalar(Expr::Int(i)) if i >= 0 => i as u128,
                    _ => return None,
                };
                targets.target_for_value(v)
            }
            TerminatorKind::Call {
                func,
                args,
                destination,
                target: Some(next),
                ..
            } => {
                let (nested, _) = func.const_fn_def()?;
                let mut nested_args = Vec::with_capacity(args.len());
                for a in args {
                    nested_args.push(resolve_op(&a.node, &env)?);
                }
                let ret = eval_pure_constructor(tcx, nested, &nested_args, depth + 1)?;
                env.insert(destination.local, ret);
                *next
            }
            _ => return None,
        };
    }
    None
}

fn collect_body_inits<'tcx>(
    tcx: TyCtxt<'tcx>,
    body: &Body<'tcx>,
) -> (Map<Local, Expr>, Map<Local, (String, Map<String, Expr>, bool)>) {
    let mut assign_count = Map::<Local, usize>::new();
    let mut mutated = Set::<Local>::new();
    let mut call_mutated = Set::<Local>::new();
    for arg in body.args_iter() {
        mutated.insert(arg);
        call_mutated.insert(arg);
    }
    for bb in body.basic_blocks.iter() {
        for stmt in &bb.statements {
            if let StatementKind::Assign(pair) = &stmt.kind {
                let (dst, rv) = &**pair;
                *assign_count.entry(dst.local).or_default() += 1;
                if !dst.projection.is_empty() {
                    mutated.insert(dst.local);
                    call_mutated.insert(dst.local);
                }
                match rv {
                    Rvalue::Ref(_, rustc_middle::mir::BorrowKind::Mut { .. }, p)
                    | Rvalue::RawPtr(rustc_middle::mir::RawPtrKind::Mut, p) => {
                        mutated.insert(p.local);
                        call_mutated.insert(p.local);
                    }
                    _ => {}
                }
            }
        }
        if let TerminatorKind::Call { destination, .. } = &bb.terminator().kind {
            *assign_count.entry(destination.local).or_default() += 1;
            mutated.insert(destination.local);
        }
    }

    let is_ssa = |l: Local| assign_count.get(&l) == Some(&1) && !mutated.contains(&l);
    let is_call_ssa = |l: Local| assign_count.get(&l) == Some(&1) && !call_mutated.contains(&l);

    let mut const_locals = Map::<Local, Expr>::new();
    let mut struct_inits = Map::<Local, (String, Map<String, Expr>, bool)>::new();

    for _ in 0..8 {
        let mut changed = false;
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                let StatementKind::Assign(pair) = &stmt.kind else {
                    continue;
                };
                let (dst, rv) = &**pair;
                if !dst.projection.is_empty() || !is_ssa(dst.local) {
                    continue;
                }
                match rv {
                    Rvalue::Use(op, _) => {
                        let resolved = const_expr(tcx, body, op).or_else(|| {
                            operand(op)
                                .filter(|p| p.projection.is_empty())
                                .and_then(|p| const_locals.get(&p.local).cloned())
                        });
                        if let Some(expr) = resolved
                            && const_locals.get(&dst.local) != Some(&expr)
                        {
                            const_locals.insert(dst.local, expr);
                            changed = true;
                        }
                        if let Some(p) = operand(op).filter(|p| p.projection.is_empty())
                            && let Some(st) = struct_inits.get(&p.local).cloned()
                            && !struct_inits.contains_key(&dst.local)
                        {
                            struct_inits.insert(dst.local, st);
                            changed = true;
                        }
                    }
                    Rvalue::UnaryOp(UnOp::Neg, op) => {
                        let resolved = const_expr(tcx, body, op).or_else(|| {
                            operand(op)
                                .filter(|p| p.projection.is_empty())
                                .and_then(|p| const_locals.get(&p.local).cloned())
                        });
                        if let Some(Expr::Int(v)) = resolved
                            && let Some(neg) = v.checked_neg()
                            && const_locals.get(&dst.local) != Some(&Expr::Int(neg))
                        {
                            const_locals.insert(dst.local, Expr::Int(neg));
                            changed = true;
                        }
                    }
                    Rvalue::Aggregate(k, fields) => {
                        if let AggregateKind::Adt(id, _, ..) = &**k
                            && tcx.adt_def(*id).is_struct()
                        {
                            let adt = tcx.adt_def(*id);
                            let sname = tcx.item_name(*id).to_string();
                            let mut vals = Map::new();
                            let mut complete = true;
                            for (f, v) in adt.non_enum_variant().fields.iter().zip(fields.iter()) {
                                let fty = v.ty(body, tcx);
                                if is_scalar_ty(fty) {
                                    let resolved = const_expr(tcx, body, v).or_else(|| {
                                        operand(v)
                                            .filter(|p| p.projection.is_empty())
                                            .and_then(|p| const_locals.get(&p.local).cloned())
                                    });
                                    if let Some(expr) = resolved {
                                        vals.insert(f.name.to_string(), expr);
                                    } else {
                                        complete = false;
                                    }
                                }
                            }
                            let entry = (sname, vals, complete);
                            if struct_inits.get(&dst.local) != Some(&entry) {
                                struct_inits.insert(dst.local, entry);
                                changed = true;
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
                && destination.projection.is_empty()
                && is_call_ssa(destination.local)
                && let Some((callee, _)) = func.const_fn_def()
                && callee.is_local()
            {
                let mut folded_args = Vec::with_capacity(args.len());
                let mut all_const = true;
                for a in args {
                    if let Some(e) = const_expr(tcx, body, &a.node).or_else(|| {
                        operand(&a.node)
                            .filter(|p| p.projection.is_empty())
                            .and_then(|p| const_locals.get(&p.local).cloned())
                    }) {
                        folded_args.push(ConstValue::Scalar(e));
                    } else if let Some(p) = operand(&a.node).filter(|p| p.projection.is_empty())
                        && let Some((sn, vals, comp)) = struct_inits.get(&p.local)
                    {
                        folded_args.push(ConstValue::Struct(sn.clone(), vals.clone(), *comp));
                    } else {
                        all_const = false;
                        break;
                    }
                }
                if all_const
                    && let Some(ret) = eval_pure_constructor(tcx, callee, &folded_args, 0)
                {
                    match ret {
                        ConstValue::Scalar(e) => {
                            if const_locals.get(&destination.local) != Some(&e) {
                                const_locals.insert(destination.local, e);
                                changed = true;
                            }
                        }
                        ConstValue::Struct(sn, vals, comp) => {
                            let entry = (sn, vals, comp);
                            if struct_inits.get(&destination.local) != Some(&entry) {
                                struct_inits.insert(destination.local, entry);
                                changed = true;
                            }
                        }
                    }
                }
            }
        }
        if !changed {
            break;
        }
    }
    (const_locals, struct_inits)
}

fn resolve_init_lock<'tcx>(
    tcx: TyCtxt<'tcx>,
    body: &Body<'tcx>,
    start: Local,
    aliases: &Map<Local, String>,
    is_rwlock: bool,
) -> String {
    let mut debug_names = Map::<Local, String>::new();
    for info in &body.var_debug_info {
        if let VarDebugInfoContents::Place(p) = info.value
            && p.projection.is_empty()
        {
            debug_names.insert(p.local, sanitize_name(info.name.as_str()));
        }
    }
    let mut cur = start;
    let mut seen = Set::new();
    for _ in 0..16 {
        if !seen.insert(cur) {
            break;
        }
        if let Some(a) = aliases.get(&cur) {
            return a.clone();
        }
        if let Some(d) = debug_names.get(&cur) {
            return d.clone();
        }
        let mut next = None;
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                let StatementKind::Assign(pair) = &stmt.kind else {
                    continue;
                };
                let (dst, rv) = &**pair;
                match rv {
                    Rvalue::Use(op, _)
                        if dst.projection.is_empty() && operand(op) == Some(Place::from(cur)) =>
                    {
                        next = Some(dst.local);
                    }
                    Rvalue::Aggregate(k, fields) => {
                        if let AggregateKind::Adt(id, _, ..) = &**k
                            && tcx.adt_def(*id).is_struct()
                        {
                            for (f, v) in tcx
                                .adt_def(*id)
                                .non_enum_variant()
                                .fields
                                .iter()
                                .zip(fields.iter())
                            {
                                if operand(v) == Some(Place::from(cur)) {
                                    return format!("lock_{}", sanitize_name(f.name.as_str()));
                                }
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
                && let Some((callee, _)) = func.const_fn_def()
                && matches!(
                    primitives::classify_path(&tcx.def_path_str(callee)),
                    Some(PrimitiveOp::ArcNew | PrimitiveOp::BoxNew)
                )
                && args.first().and_then(|a| operand(&a.node)) == Some(Place::from(cur))
            {
                next = Some(destination.local);
            }
        }
        if let Some(n) = next {
            cur = n;
        } else {
            break;
        }
    }
    if is_rwlock {
        "rwlock".into()
    } else {
        "mutex".into()
    }
}

fn lock_acquire_kind(kind: LockKind, method: LockMethod) -> &'static str {
    match (kind, method) {
        (LockKind::Mutex, _) => "mutex_lock",
        (LockKind::RwLock, LockMethod::Read | LockMethod::TryRead) => "rwlock_read",
        (LockKind::RwLock, LockMethod::Write | LockMethod::TryWrite) => "rwlock_write",
        _ => "mutex_lock",
    }
}

fn resolve_place_res<'tcx>(
    body: &Body<'tcx>,
    p: Place<'tcx>,
    pt_locals: &Map<Local, ResRef>,
) -> Option<ResRef> {
    let mut cur = pt_locals.get(&p.local)?.clone();
    for elem in p.projection.iter() {
        match elem {
            ProjectionElem::Deref | ProjectionElem::Downcast(..) => {}
            ProjectionElem::Field(i, fty) => match cur {
                ResRef::Fields(map) => {
                    cur = map.get(&i.as_usize())?.clone();
                }
                ResRef::Dynamic => return Some(ResRef::Dynamic),
                ResRef::Single(id) => {
                    if primitives::is_sync_or_guard_ty(&fty.to_string()) {
                        cur = ResRef::Single(id);
                    } else {
                        return None;
                    }
                }
            },
            ProjectionElem::Index(_)
            | ProjectionElem::ConstantIndex { .. }
            | ProjectionElem::Subslice { .. } => return Some(ResRef::Dynamic),
            _ => return None,
        }
    }
    let _ = body;
    Some(cur)
}

/// True when `Call` is a pure lock poison-recovery call such as
/// `state.lock().unwrap_or_else(|e| e.into_inner())` or
/// `state.lock().unwrap_or_else(PoisonError::into_inner)`.
/// Rejects closures containing unsafe code or any call other than `PoisonError::into_inner`.
pub(crate) fn is_poison_recover_call<'tcx>(
    tcx: TyCtxt<'tcx>,
    path: &str,
    args: &[rustc_span::Spanned<Operand<'tcx>>],
    body: &Body<'tcx>,
    dst_local: Local,
) -> bool {
    if !path.ends_with("::unwrap_or_else")
        || !(path.starts_with("core::result::")
            || path.starts_with("std::result::")
            || path.contains("Result"))
    {
        return false;
    }
    let dst_ty = body.local_decls[dst_local].ty.to_string();
    if primitives::classify_guard_type(&dst_ty).is_none() {
        return false;
    }
    let Some(cb_arg) = args.get(1) else {
        return false;
    };
    let cb_ty = cb_arg.node.ty(body, tcx);
    match cb_ty.kind() {
        rustc_middle::ty::FnDef(def_id, _) => {
            let cb_path = tcx.def_path_str(*def_id);
            cb_path.contains("PoisonError") && cb_path.ends_with("::into_inner")
        }
        rustc_middle::ty::Closure(def_id, _) => {
            if let Some(lid) = def_id.as_local()
                && let Some(hir) = tcx.hir_maybe_body_owned_by(lid)
            {
                use rustc_hir::intravisit::Visitor;
                let mut safety = Safety(vec![]);
                safety.visit_body(hir);
                if !safety.0.is_empty() {
                    return false;
                }
            }
            let cb_body = tcx.optimized_mir(*def_id);
            let mut saw_into_inner = false;
            for bb in cb_body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
                if let TerminatorKind::Call { func, .. } = &bb.terminator().kind {
                    let Some((callee, _)) = func.const_fn_def() else {
                        return false;
                    };
                    let cpath = tcx.def_path_str(callee);
                    if cpath.contains("PoisonError") && cpath.ends_with("::into_inner") {
                        saw_into_inner = true;
                    } else {
                        return false;
                    }
                }
            }
            saw_into_inner
        }
        _ => false,
    }
}

pub fn extract(tcx: TyCtxt<'_>, map: Option<&Value>) -> SyncIR {
    let pt = points_to::analyze(tcx);

    let mut sections = vec![];
    let mut all_o3_sites = Vec::<(String, BasicBlock, usize)>::new();
    let mut inst_ins = Map::<String, Map<BasicBlock, Set<String>>>::new();
    let mut call_held_edges = Vec::<(String, String, Set<String>)>::new();
    let mut initializations = vec![];
    let mut seen_inits = Set::<(points_to::DefKey, BasicBlock)>::new();
    let mut facts = MirFacts::default();
    let mut locations = Map::new();
    let mut resources = Set::new();
    let mut kinds = Map::<String, &str>::new();
    let mut functions: Vec<Value> = vec![];
    let mut calls = Map::<String, Vec<(String, SourceSpan)>>::new();
    let mut purity_calls = Map::<String, Vec<(String, SourceSpan)>>::new();
    let mut sync_sites = vec![];
    let mut unsafe_sites = vec![];
    let mut atomics = Map::<String, bool>::new();
    let mut atomic_initials = Map::<String, i64>::new();
    let mut bool_initial = Map::<String, i64>::new();
    let mut numeric_initial = Map::<String, i64>::new();
    let mut numeric_locks = Set::new();
    let mut field_initial = Map::<String, Vec<i64>>::new();
    let mut barrier_counts = Map::<String, Option<i64>>::new();
    let mut semaphore_counts = Map::<String, Option<i64>>::new();
    let mut used_channels = Set::<String>::new();
    let mut channel_caps = Map::<String, Option<i64>>::new();
    let mut std_mpsc_used_span: Option<SourceSpan> = None;

    for (id, meta) in &pt.allocs_by_id {
        match meta.kind {
            SyncKind::Atomic => {
                if let Some(init) = meta.atomic_init {
                    atomic_initials.insert(id.clone(), init);
                }
            }
            SyncKind::Barrier => {
                barrier_counts.insert(id.clone(), meta.count);
            }
            SyncKind::Semaphore => {
                semaphore_counts.insert(id.clone(), meta.count);
            }
            SyncKind::Channel => {
                channel_caps.insert(id.clone(), meta.capacity);
            }
            _ => {}
        }
    }

    let tracks_wait = tcx.mir_keys(()).iter().any(|id| {
        let d = id.to_def_id();
        matches!(
            tcx.def_kind(d),
            rustc_hir::def::DefKind::Fn
                | rustc_hir::def::DefKind::Closure
                | rustc_hir::def::DefKind::AssocFn
        ) && tcx
            .optimized_mir(d)
            .local_decls
            .iter()
            .any(|decl| decl.ty.to_string().contains("Condvar"))
    });
    let mut bool_locks = Set::new();

    facts.soundness_boundary = SoundnessBoundary {
        unsafe_free: true,
        color_complete: pt.color_complete,
        alias_complete: pt.alias_complete,
        ..Default::default()
    };

    for inst in &pt.instances {
        let d = inst.def_id;
        let local_id = d.as_local();
        let body = tcx.optimized_mir(d);
        let n = inst.inst_name.clone();

        if let Some(layout) = body
            .coroutine
            .as_ref()
            .and_then(|c| c.coroutine_layout.as_ref())
        {
            for (variant, fields) in layout.variant_fields.iter_enumerated().skip(3) {
                for saved in fields {
                    let ty = layout.field_tys[*saved].ty.to_string();
                    if primitives::is_blocking_guard_across_await(&ty) {
                        facts.lock_across_await.push(Suspension {
                            fn_name: n.clone(),
                            yield_span: span(tcx, layout.variant_source_info[variant].span),
                            held_guard_type: ty,
                            resource: format!("saved{}", saved.as_usize()),
                        });
                    }
                }
            }
        }
        if facts.effects.contains_key(&n) {
            facts.soundness_boundary.color_complete = false;
        }
        let mut ops = vec![];
        let mut effects = Effects::default();
        if let Some(lid) = local_id
            && let Some(hir) = tcx.hir_maybe_body_owned_by(lid)
        {
            use rustc_hir::intravisit::Visitor;
            let mut safety = Safety(vec![]);
            safety.visit_body(hir);
            unsafe_sites.extend(safety.0.iter().map(|s| (n.clone(), span(tcx, *s))));
            if !safety.0.is_empty()
                || (matches!(
                    tcx.def_kind(d),
                    rustc_hir::def::DefKind::Fn | rustc_hir::def::DefKind::AssocFn
                ) && tcx.fn_sig(d).skip_binder().safety().is_unsafe())
            {
                facts.soundness_boundary.unsafe_free = false;
                effects.has_unsafe = true;
            }
        }

        let mut aliases = Map::<Local, String>::new();
        let (const_locals, struct_inits) = collect_body_inits(tcx, body);
        let mut changes = Map::<BasicBlock, Vec<(String, bool)>>::new();
        let mut sites = vec![];
        let mut local_call_sites = Vec::<(BasicBlock, String)>::new();
        let mut held = Map::<String, SourceSpan>::new();
        let mut dependencies = Map::<Local, Set<String>>::new();
        let mut decisions = Set::<String>::new();
        let mut reads = Map::<String, (String, SourceSpan)>::new();
        let mut released = Map::<String, SourceSpan>::new();
        let mut handles = Map::<Local, String>::new();
        let mut scope_handles = Vec::<(BasicBlock, String)>::new();
        let mut explicitly_joined = Set::<String>::new();
        let mut sem_permits = Map::<Local, String>::new();
        let mut orderings = Map::new();
        let mut locals = Vec::new();
        let mut bool_reads = Map::<Local, String>::new();
        let mut int_reads = Map::<Local, String>::new();
        let mut lock_ids = Map::<BasicBlock, String>::new();
        let mut conditional = Map::<Local, Local>::new();
        let mut pending_lock_kind = Map::<Local, (LockKind, LockMethod)>::new();
        let mut deferred = Set::<Local>::new();
        let mut deferred_sem = Map::<Local, String>::new();

        // Seed `aliases` from points-to analysis for single resolved resource locals.
        // For unreachable (library-style) functions, seed param names from debug info first.
        if !inst.reachable_from_main {
            for info in &body.var_debug_info {
                if let VarDebugInfoContents::Place(p) = info.value
                    && p.projection.is_empty()
                {
                    let ty = body.local_decls[p.local].ty.peel_refs().to_string();
                    if primitives::is_sync_resource_ty(&ty) {
                        aliases.insert(p.local, sanitize_name(info.name.as_str()));
                    }
                }
            }
            for arg in body.args_iter() {
                let ty = body.local_decls[arg].ty.peel_refs().to_string();
                if ty.contains("Mutex<") || ty.contains("RwLock<") {
                    aliases
                        .entry(arg)
                        .or_insert_with(|| format!("arg{}", arg.as_usize()));
                }
            }
        }
        for (l, rref) in &inst.locals {
            if let ResRef::Single(id) = rref {
                aliases.insert(*l, id.clone());
            }
        }

        // LockResult / Option / Try::branch patterns move the guard or permit only on the Ok/Some/Continue edge.
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && let Rvalue::Use(op, _) = &pair.1
                    && let Some(src) = operand(op)
                    && src
                        .projection
                        .iter()
                        .any(|p| matches!(p, ProjectionElem::Downcast(..)))
                {
                    let dst_ty = body.local_decls[pair.0.local].ty.to_string();
                    if primitives::classify_guard_type(&dst_ty).is_some() {
                        conditional.insert(src.local, pair.0.local);
                    }
                }
            }
        }

        for decl in body.local_decls.iter() {
            let t = decl.ty.to_string();
            if (t.contains("dyn ") && !t.contains("Any +"))
                || (t.contains("Vec<") && t.contains("Mutex<"))
            {
                facts.soundness_boundary.alias_complete = false;
            }
            // Note: raw pointer dereference in Rust requires `unsafe` and is already caught
            // by the HIR `Safety` visitor above; safe address casts (`&T as *const T as usize`)
            // under `#![forbid(unsafe_code)]` do not violate `unsafe_free`.
        }

        for (bid, bb) in body
            .basic_blocks
            .iter_enumerated()
            .filter(|(_, b)| !b.is_cleanup)
        {
            let line = std::cell::Cell::new(0usize);
            let mut emit_raw = |mut op: Value, sid: Option<String>, pos: &SourceSpan| {
                let sid = sid.unwrap_or_else(|| {
                    let s = if line.get() == 0 {
                        format!("{bid:?}")
                    } else {
                        format!("{bid:?}_{}", line.get())
                    };
                    line.set(line.get() + 1);
                    s
                });
                locations.insert(format!("main::{n}::{sid}"), pos.clone());
                op["sid"] = sid.into();
                ops.push(op);
            };
            macro_rules! emit {
                ($op:expr, $pos:expr $(,)?) => {
                    emit_raw($op, None, $pos)
                };
            }
            macro_rules! emit_with_sid {
                ($op:expr, $sid:expr, $pos:expr $(,)?) => {
                    emit_raw($op, Some($sid), $pos)
                };
            }

            for s in &bb.statements {
                let StatementKind::Assign(pair) = &s.kind else {
                    continue;
                };
                let (dst, rv) = &**pair;
                let pos = span(tcx, s.source_info.span);
                if let Rvalue::Aggregate(k, _) = rv
                    && let AggregateKind::Adt(id, v, ..) = &**k
                    && tcx.item_name(*id).as_str() == "Ordering"
                {
                    orderings.insert(dst.local, tcx.adt_def(*id).variant(*v).name.to_string());
                }
                if let Rvalue::Use(Operand::Constant(c), _) = rv
                    && let Some(rustc_middle::mir::interpret::Scalar::Ptr(ptr, _)) =
                        c.const_.try_to_scalar()
                    && let rustc_middle::mir::interpret::GlobalAlloc::Static(id) =
                        tcx.global_alloc(ptr.provenance.alloc_id())
                {
                    aliases.insert(
                        dst.local,
                        format!("static_{}", sanitize_name(&tcx.def_path_str(id))),
                    );
                }
                let src = match rv {
                    Rvalue::Ref(_, _, p) => Some(*p),
                    Rvalue::Use(op, _) => operand(op),
                    _ => None,
                };
                if tracks_wait
                    && let Rvalue::Aggregate(k, fields) = rv
                    && let AggregateKind::Adt(id, _, ..) = &**k
                    && tcx.adt_def(*id).is_struct()
                {
                    for (f, v) in tcx
                        .adt_def(*id)
                        .non_enum_variant()
                        .fields
                        .iter()
                        .zip(fields.iter())
                    {
                        if let Some(init) = constant(v) {
                            field_initial
                                .entry(f.name.to_string())
                                .or_default()
                                .push(init);
                        }
                    }
                }
                if let Rvalue::BinaryOp(op, args) = rv
                    && let Some(p) = operand(&args.0)
                    && let Some(x) = int_reads.get(&p.local)
                    && let Some(v) = constant(&args.1)
                {
                    let cmp = match op {
                        BinOp::Eq => Some("=="),
                        BinOp::Ne => Some("!="),
                        BinOp::Le => Some("<="),
                        BinOp::Lt => Some("<"),
                        BinOp::Gt => Some(">"),
                        BinOp::Ge => Some(">="),
                        _ => None,
                    };
                    if let Some(cmp) = cmp {
                        bool_reads.insert(dst.local, format!("{x} {cmp} {v}"));
                    }
                }
                let mut carried = Set::new();
                let mut inherit = |p: Place<'_>| {
                    if let Some(from) = dependencies.get(&p.local) {
                        carried.extend(from.iter().cloned());
                    }
                };
                if let Some(p) = src {
                    inherit(p)
                }
                if let Rvalue::BinaryOp(_, pair) = rv {
                    for op in [&pair.0, &pair.1] {
                        if let Some(p) = operand(op) {
                            inherit(p)
                        }
                    }
                }
                if let Some(p) = src {
                    if let Some(h) = handles.get(&p.local).cloned() {
                        handles.insert(dst.local, h);
                    }
                    if conditional.get(&p.local) == Some(&dst.local) {
                        if let Some(r) = deferred_sem.get(&p.local).cloned() {
                            sem_permits.insert(dst.local, r.clone());
                            aliases.insert(dst.local, r.clone());
                            emit!(
                                json!({"kind":"semaphore_acquire","resource":r,"count":1}),
                                &pos,
                            );
                        } else if let Some(r) = aliases.get(&p.local).cloned() {
                            let (lk, lm) = pending_lock_kind
                                .get(&p.local)
                                .copied()
                                .unwrap_or((LockKind::Mutex, LockMethod::Lock));
                            let op_kind = lock_acquire_kind(lk, lm);
                            held.insert(r.clone(), pos.clone());
                            changes.entry(bid).or_default().push((r.clone(), true));
                            aliases.insert(dst.local, r.clone());
                            emit!(json!({"kind":op_kind,"resource":r}), &pos);
                        }
                    }

                    // Resolve resource ID via points-to first, then field fallback.
                    let pt_res = resolve_place_res(body, p, &inst.locals).and_then(|rr| match rr {
                        ResRef::Single(id) => Some(id),
                        ResRef::Dynamic => None,
                        ResRef::Fields(_) => None,
                    });
                    let has_downcast = p
                        .projection
                        .iter()
                        .any(|e| matches!(e, ProjectionElem::Downcast(..)));
                    let field_fallback = if !has_downcast
                        && conditional.get(&p.local) != Some(&dst.local)
                    {
                        p.projection.iter().find_map(|e| {
                            if let ProjectionElem::Field(i, ty) = e
                                && primitives::is_sync_resource_ty(&ty.to_string())
                            {
                                Some(
                                    field_name(body, p)
                                        .map(|key| format!("lock_{}", sanitize_name(&key)))
                                        .unwrap_or_else(|| format!("lock{}", i.as_u32())),
                                )
                            } else {
                                None
                            }
                        })
                    } else {
                        None
                    };
                    let resolved = pt_res
                        .or(field_fallback)
                        .or_else(|| aliases.get(&p.local).cloned());
                    if let Some(r) = resolved {
                        aliases.insert(dst.local, r.clone());
                        if !p.projection.is_empty()
                            && held.contains_key(&r)
                            && !conditional.contains_key(&p.local)
                            && matches!(rv, Rvalue::Use(..))
                            && !matches!(
                                kinds.get(&r),
                                Some(&"Barrier" | &"Semaphore" | &"Channel" | &"Condvar")
                            )
                        {
                            let ty = body.local_decls[dst.local].ty;
                            if tracks_wait && (ty.is_bool() || ty.is_integral()) {
                                let key = format!("pred{}", dst.local.as_usize());
                                let field = field_name(body, p);
                                let id = (r.clone(), field.clone());
                                let resource =
                                    format!("ready_{}_{}", r, field.as_deref().unwrap_or("value"));
                                if ty.is_bool() {
                                    bool_locks.insert(id);
                                    bool_reads.insert(dst.local, format!("{key} == true"));
                                } else {
                                    numeric_locks.insert(id);
                                    int_reads.insert(dst.local, key.clone());
                                }
                                locals.push(json!({"name":key,"type":if ty.is_bool(){"Bool"}else{"Int"},"modeled":true,"init":if ty.is_bool(){json!(false)}else{json!(0)}}));
                                emit!(
                                    json!({"kind":"read_shared","resource":resource,"dst":key}),
                                    &pos,
                                );
                            }
                            carried.insert(r.clone());
                            reads.insert(r.clone(), (format!("{:?}", dst.local), pos.clone()));
                            effects.shared_reads.insert(r.clone());
                            sites.push((bid, facts.o3_data_guards.len()));
                            facts.o3_data_guards.push(Access {
                                field: field_name(body, p).unwrap_or_else(|| r.clone()),
                                access_kind: AccessKind::Read,
                                required_lock: Some(r),
                                definitely_held_locks: held.keys().cloned().collect(),
                                span: pos.clone(),
                            });
                        }
                    }
                }
                if dst.projection.is_empty() {
                    dependencies.insert(dst.local, carried.clone());
                }
                if !dst.projection.is_empty()
                    && let Some(r) = aliases.get(&dst.local)
                    && matches!(kinds.get(r), Some(&"Mutex" | &"RwLock") | None)
                {
                    let ty = dst.ty(body, tcx).ty;
                    if tracks_wait && (ty.is_bool() || ty.is_integral()) {
                        let field = field_name(body, *dst);
                        let resource =
                            format!("ready_{}_{}", r, field.as_deref().unwrap_or("value"));
                        let id = (r.clone(), field);
                        if ty.is_bool() {
                            bool_locks.insert(id);
                        } else {
                            numeric_locks.insert(id);
                        }
                        if let Rvalue::Use(op, _) = rv
                            && let Some(v) = constant(op)
                        {
                            emit!(
                                json!({"kind":"write_shared","resource":resource,"expr":if ty.is_bool(){(v!=0).to_string()}else{v.to_string()}}),
                                &pos,
                            );
                        } else {
                            unsupported(&mut facts, "dynamic_predicate_write", &pos);
                        }
                    }
                    effects.shared_writes.insert(r.clone());
                    sites.push((bid, facts.o3_data_guards.len()));
                    facts.o3_data_guards.push(Access {
                        field: field_name(body, *dst).unwrap_or_else(|| r.clone()),
                        access_kind: AccessKind::Write,
                        required_lock: Some(r.clone()),
                        definitely_held_locks: held.keys().cloned().collect(),
                        span: pos.clone(),
                    });
                    if let (Some((v, a)), Some(b), Some(c)) = (
                        reads
                            .get(r)
                            .filter(|_| carried.contains(r) || decisions.contains(r)),
                        released.get(r),
                        held.get(r),
                    ) {
                        facts.toctou_splits.push(Split {
                            fn_name: n.clone(),
                            resource: r.clone(),
                            read_span: a.clone(),
                            drop_span: b.clone(),
                            reacquire_span: c.clone(),
                            write_span: pos.clone(),
                            carried_var: v.clone(),
                        });
                    }
                }
            }

            let t = bb.terminator();
            let pos = span(tcx, t.source_info.span);
            let mut drop = None;
            let mut drop_sem = None;
            let mut emitted_own_flow = false;

            match &t.kind {
                TerminatorKind::Call {
                    func,
                    args,
                    destination,
                    ..
                } => {
                    let Some((callee, _)) = func.const_fn_def() else {
                        facts.soundness_boundary.alias_complete = false;
                        emit!(json!({"kind":"return"}), &pos);
                        continue;
                    };
                    let path = tcx.def_path_str(callee);
                    let prim = primitives::classify_path(&path);
                    let arg_place = args.first().and_then(|a| operand(&a.node));
                    let arg = arg_place.map(|p| p.local);
                    let resolve_arg = |idx: usize| -> (Option<String>, bool) {
                        let Some(p) = args.get(idx).and_then(|a| operand(&a.node)) else {
                            return (None, false);
                        };
                        if let Some(rr) = resolve_place_res(body, p, &inst.locals) {
                            match rr {
                                ResRef::Single(id) => return (Some(id), false),
                                ResRef::Dynamic => return (None, true),
                                ResRef::Fields(_) => {}
                            }
                        }
                        (aliases.get(&p.local).cloned(), false)
                    };
                    let (binding, binding_dyn) = resolve_arg(0);

                    match prim {
                        Some(PrimitiveOp::Atomic { method }) => {
                            if method == AtomicMethod::New {
                                if let Some(v) = args.first().and_then(|a| constant(&a.node)) {
                                    if let Some(meta) = pt.allocs_by_site.get(&(points_to::def_key(d), bid)) {
                                        atomic_initials.insert(meta.id.clone(), v);
                                    }
                                } else {
                                    unsupported(&mut facts, "dynamic_atomic_initializer", &pos);
                                }
                            } else {
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                if binding_dyn {
                                    facts.soundness_boundary.alias_complete = false;
                                }
                                let r = binding.unwrap_or_else(|| "atomic_value".into());
                                let boolean =
                                    args[0].node.ty(body, tcx).to_string().contains("bool");
                                atomics.insert(r.clone(), boolean);
                                let ord = |index: usize| {
                                    args.get(index)
                                        .and_then(|a| operand(&a.node))
                                        .and_then(|p| orderings.get(&p.local))
                                };
                                let val = |index: usize| {
                                    args.get(index).and_then(|a| constant(&a.node)).map(|v| {
                                        if boolean {
                                            (v != 0).to_string()
                                        } else {
                                            v.to_string()
                                        }
                                    })
                                };
                                let dst = format!("atomic_result_{}", destination.local.as_usize());
                                let mut emit_atomic = |op: Value| {
                                    if method != AtomicMethod::Store {
                                        locals.push(json!({"name":dst,"type":if boolean{"Bool"}else{"Int"},"modeled":true,"init":if boolean{json!(false)}else{json!(0)}}));
                                    }
                                    emit!(op, &pos)
                                };
                                match method {
                                    AtomicMethod::Load if ord(1).is_some() => emit_atomic(
                                        json!({"kind":"atomic_load","resource":r,"dst":dst,"ordering":ord(1)}),
                                    ),
                                    AtomicMethod::Store if ord(2).is_some() && val(1).is_some() => {
                                        emit_atomic(
                                            json!({"kind":"atomic_store","resource":r,"value":val(1),"ordering":ord(2)}),
                                        )
                                    }
                                    AtomicMethod::FetchAdd
                                        if ord(2).is_some() && val(1).is_some() =>
                                    {
                                        emit_atomic(
                                            json!({"kind":"atomic_cas","resource":r,"expected":r,"desired":format!("{r} + {}",val(1).unwrap()),"dst":dst,"ordering":ord(2)}),
                                        )
                                    }
                                    AtomicMethod::FetchSub
                                        if ord(2).is_some() && val(1).is_some() =>
                                    {
                                        emit_atomic(
                                            json!({"kind":"atomic_cas","resource":r,"expected":r,"desired":format!("{r} - {}",val(1).unwrap()),"dst":dst,"ordering":ord(2)}),
                                        )
                                    }
                                    AtomicMethod::Swap if ord(2).is_some() && val(1).is_some() => {
                                        emit_atomic(
                                            json!({"kind":"atomic_cas","resource":r,"expected":r,"desired":val(1),"dst":dst,"ordering":ord(2)}),
                                        )
                                    }
                                    AtomicMethod::CompareExchange
                                        if ord(3).is_some()
                                            && ord(4).is_some()
                                            && val(1).is_some()
                                            && val(2).is_some() =>
                                    {
                                        effects.sync_effects.insert(format!(
                                            "compare_exchange_failure_{r}_{}",
                                            ord(4).unwrap()
                                        ));
                                        emit_atomic(
                                            json!({"kind":"atomic_cas","resource":r,"expected":val(1),"desired":val(2),"dst":dst,"ordering":ord(3)}),
                                        )
                                    }
                                    AtomicMethod::CompareExchangeWeak
                                        if ord(3).is_some()
                                            && ord(4).is_some()
                                            && val(1).is_some()
                                            && val(2).is_some() =>
                                    {
                                        effects.sync_effects.insert(format!(
                                            "compare_exchange_weak_failure_{r}_{}",
                                            ord(4).unwrap()
                                        ));
                                        locals.push(json!({"name":dst,"type":if boolean{"Bool"}else{"Int"},"modeled":true,"init":if boolean{json!(false)}else{json!(0)}}));
                                        let ok_sid = format!("{bid:?}_cas_ok");
                                        let fail_sid = format!("{bid:?}_cas_fail");
                                        let done_sid = format!("{bid:?}_cas_done");
                                        emit!(
                                            json!({"kind":"branch","nondeterministic":true,"cond":"0 == 0","then":ok_sid,"else":fail_sid}),
                                            &pos,
                                        );
                                        emit_with_sid!(
                                            json!({"kind":"atomic_cas","resource":r,"expected":val(1),"desired":val(2),"dst":dst,"ordering":ord(3)}),
                                            ok_sid,
                                            &pos,
                                        );
                                        emit!(json!({"kind":"goto","target":done_sid}), &pos);
                                        emit_with_sid!(
                                            json!({"kind":"atomic_load","resource":r,"dst":dst,"ordering":ord(4)}),
                                            fail_sid,
                                            &pos,
                                        );
                                        emit_with_sid!(json!({"kind":"nop"}), done_sid, &pos);
                                    }
                                    _ => unsupported(&mut facts, &path, &pos),
                                }
                            }
                        }
                        Some(PrimitiveOp::Channel { lib, method }) => match method {
                            ChannelMethod::BoundedNew => {
                                if args.first().and_then(|a| constant(&a.node)).is_none() {
                                    unsupported(&mut facts, "unbounded_or_dynamic_channel", &pos);
                                }
                            }
                            ChannelMethod::UnboundedNew => {
                                unsupported(&mut facts, "unbounded_or_dynamic_channel", &pos);
                            }
                            ChannelMethod::OneshotNew => {}
                            ChannelMethod::Send
                            | ChannelMethod::Recv
                            | ChannelMethod::TrySend
                            | ChannelMethod::TryRecv => {
                                effects.sync_effects.insert(path.clone());
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                let Some(chan_id) = binding.filter(|_| !binding_dyn) else {
                                    facts.soundness_boundary.alias_complete = false;
                                    continue;
                                };
                                used_channels.insert(chan_id.clone());
                                if lib == primitives::ChannelLib::StdMpsc
                                    && std_mpsc_used_span.is_none()
                                {
                                    std_mpsc_used_span = Some(pos.clone());
                                }
                                if matches!(method, ChannelMethod::Send | ChannelMethod::TrySend) {
                                    if let Some(value) = args.get(1).and_then(|a| constant(&a.node))
                                    {
                                        emit!(
                                            json!({"kind":"channel_send","channel":chan_id,"value":value.to_string()}),
                                            &pos,
                                        );
                                    } else {
                                        unsupported(
                                            &mut facts,
                                            "nonconstant_channel_payload",
                                            &pos,
                                        );
                                    }
                                } else {
                                    emit!(
                                        json!({"kind":"channel_recv","channel":chan_id,"dst":"_"}),
                                        &pos,
                                    );
                                }
                            }
                        },
                        Some(PrimitiveOp::Barrier { method }) => match method {
                            BarrierMethod::New => {
                                if let Some(c) = args.first().and_then(|a| constant(&a.node)) {
                                    if let Some(meta) = pt.allocs_by_site.get(&(points_to::def_key(d), bid)) {
                                        barrier_counts.insert(meta.id.clone(), Some(c));
                                    }
                                } else {
                                    unsupported(&mut facts, "dynamic_barrier_count", &pos);
                                }
                            }
                            BarrierMethod::Wait => {
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                let Some(bar_id) = binding.filter(|_| !binding_dyn) else {
                                    facts.soundness_boundary.alias_complete = false;
                                    continue;
                                };
                                resources.insert(bar_id.clone());
                                kinds.insert(bar_id.clone(), "Barrier");
                                emit!(json!({"kind":"barrier_wait","resource":bar_id}), &pos);
                            }
                        },
                        Some(PrimitiveOp::Semaphore { method }) => match method {
                            SemaphoreMethod::New => {
                                if let Some(c) = args.first().and_then(|a| constant(&a.node)) {
                                    if let Some(meta) = pt.allocs_by_site.get(&(points_to::def_key(d), bid)) {
                                        semaphore_counts.insert(meta.id.clone(), Some(c));
                                    }
                                } else {
                                    unsupported(&mut facts, "dynamic_semaphore_permits", &pos);
                                }
                            }
                            SemaphoreMethod::Acquire => {
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                let Some(sem_id) = binding.filter(|_| !binding_dyn) else {
                                    facts.soundness_boundary.alias_complete = false;
                                    continue;
                                };
                                resources.insert(sem_id.clone());
                                kinds.insert(sem_id.clone(), "Semaphore");
                                sem_permits.insert(destination.local, sem_id.clone());
                                aliases.insert(destination.local, sem_id.clone());
                                emit!(
                                    json!({"kind":"semaphore_acquire","resource":sem_id,"count":1}),
                                    &pos,
                                );
                            }
                            SemaphoreMethod::TryAcquire => {
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                let Some(sem_id) = binding.filter(|_| !binding_dyn) else {
                                    facts.soundness_boundary.alias_complete = false;
                                    continue;
                                };
                                resources.insert(sem_id.clone());
                                kinds.insert(sem_id.clone(), "Semaphore");
                                deferred_sem.insert(destination.local, sem_id.clone());
                                deferred.insert(destination.local);
                                aliases.insert(destination.local, sem_id);
                            }
                            SemaphoreMethod::AddPermits => {
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                let Some(sem_id) = binding.filter(|_| !binding_dyn) else {
                                    facts.soundness_boundary.alias_complete = false;
                                    continue;
                                };
                                let count = args.get(1).and_then(|a| constant(&a.node)).unwrap_or(1);
                                resources.insert(sem_id.clone());
                                kinds.insert(sem_id.clone(), "Semaphore");
                                emit!(
                                    json!({"kind":"semaphore_release","resource":sem_id,"count":count}),
                                    &pos,
                                );
                            }
                        },
                        Some(PrimitiveOp::Thread { method }) => match method {
                            ThreadMethod::Spawn => {
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                let target = if let Some(sp) = inst.spawn_targets.get(&bid) {
                                    sp.clone()
                                } else {
                                    let ty = args[0].node.ty(body, tcx);
                                    let def = match ty.kind() {
                                        ty::Closure(id, _) | ty::FnDef(id, _) => *id,
                                        _ => {
                                            facts.soundness_boundary.color_complete = false;
                                            continue;
                                        }
                                    };
                                    role(&tcx.def_path_str(def))
                                };
                                let h = format!("h{}", destination.local.as_usize());
                                handles.insert(destination.local, h.clone());
                                emit!(json!({"kind":"spawn","func":target,"handle":h}), &pos);
                            }
                            ThreadMethod::Scope => {
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                let target = if let Some(st) = inst.scope_targets.get(&bid) {
                                    st.clone()
                                } else {
                                    let ty = args[0].node.ty(body, tcx);
                                    let def = match ty.kind() {
                                        ty::Closure(id, _) | ty::FnDef(id, _) => *id,
                                        _ => {
                                            facts.soundness_boundary.color_complete = false;
                                            continue;
                                        }
                                    };
                                    role(&tcx.def_path_str(def))
                                };
                                calls
                                    .entry(n.clone())
                                    .or_default()
                                    .push((target.clone(), pos.clone()));
                                purity_calls
                                    .entry(n.clone())
                                    .or_default()
                                    .push((target.clone(), pos.clone()));
                                emit!(json!({"kind":"call","func":target}), &pos);
                            }
                            ThreadMethod::ScopeSpawn => {
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                let target = if let Some(sp) = inst.spawn_targets.get(&bid) {
                                    sp.clone()
                                } else if let Some(op) = args.get(1).map(|a| &a.node) {
                                    match op.ty(body, tcx).kind() {
                                        ty::Closure(id, _) | ty::FnDef(id, _) => {
                                            role(&tcx.def_path_str(*id))
                                        }
                                        _ => {
                                            facts.soundness_boundary.color_complete = false;
                                            continue;
                                        }
                                    }
                                } else {
                                    facts.soundness_boundary.color_complete = false;
                                    continue;
                                };
                                let h = format!("sh{}", destination.local.as_usize());
                                handles.insert(destination.local, h.clone());
                                scope_handles.push((bid, h.clone()));
                                emit!(json!({"kind":"spawn","func":target,"handle":h}), &pos);
                            }
                            ThreadMethod::Join => {
                                if let Some(h) = arg.and_then(|a| handles.get(&a)).cloned() {
                                    explicitly_joined.insert(h.clone());
                                    emit!(json!({"kind":"join","handle":h}), &pos);
                                } else {
                                    facts.soundness_boundary.color_complete = false;
                                }
                            }
                        },
                        Some(PrimitiveOp::Condvar { method }) => match method {
                            CondvarMethod::New => {}
                            CondvarMethod::Wait
                            | CondvarMethod::NotifyOne
                            | CondvarMethod::NotifyAll => {
                                let cond = binding.unwrap_or_else(|| "condition".into());
                                resources.insert(cond.clone());
                                kinds.insert(cond.clone(), "Condvar");
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                if method == CondvarMethod::Wait {
                                    let (lock_opt, lock_dyn) = resolve_arg(1);
                                    if lock_dyn {
                                        facts.soundness_boundary.alias_complete = false;
                                    }
                                    if let Some(lock) = lock_opt {
                                        aliases.insert(destination.local, lock.clone());
                                        emit!(
                                            json!({"kind":"condvar_wait","condvar":cond,"lock":lock}),
                                            &pos,
                                        );
                                    } else {
                                        facts.soundness_boundary.alias_complete = false;
                                    }
                                } else {
                                    emit!(
                                        json!({"kind":if method == CondvarMethod::NotifyOne{"condvar_notify"}else{"condvar_notify_all"},"condvar":cond}),
                                        &pos,
                                    );
                                }
                            }
                        },
                        Some(PrimitiveOp::Lock { lib, kind, method }) => match method {
                            LockMethod::New => {
                                let is_rw = kind == LockKind::RwLock;
                                let lock = pt
                                    .allocs_by_site
                                    .get(&(points_to::def_key(d), bid))
                                    .map(|m| m.id.clone())
                                    .unwrap_or_else(|| {
                                        resolve_init_lock(
                                            tcx,
                                            body,
                                            destination.local,
                                            &aliases,
                                            is_rw,
                                        )
                                    });
                                if seen_inits.insert((points_to::def_key(d), bid))
                                    && let Some(arg_op) = args.first().map(|a| &a.node)
                                {
                                    let arg_ty = arg_op.ty(body, tcx);
                                    if is_scalar_ty(arg_ty) {
                                        let key = if lock == "mutex" || lock == "rwlock" {
                                            "value".to_string()
                                        } else {
                                            lock.clone()
                                        };
                                        let resolved = const_expr(tcx, body, arg_op).or_else(|| {
                                            operand(arg_op)
                                                .filter(|p| p.projection.is_empty())
                                                .and_then(|p| const_locals.get(&p.local).cloned())
                                        });
                                        let (values, complete) = match resolved {
                                            Some(v) => (Map::from([(key, v)]), true),
                                            None => (Map::new(), false),
                                        };
                                        initializations.push(InitState {
                                            struct_names: vec![],
                                            function: inst.base_name.clone(),
                                            lock: lock.clone(),
                                            values,
                                            complete,
                                            span: Some(pos.clone()),
                                        });
                                    } else if let Some(adt) = arg_ty.ty_adt_def()
                                        && adt.is_struct()
                                    {
                                        let sname = tcx.item_name(adt.did()).to_string();
                                        let (struct_names, values, complete) = operand(arg_op)
                                            .filter(|p| p.projection.is_empty())
                                            .and_then(|p| struct_inits.get(&p.local))
                                            .map(|(sn, vals, comp)| {
                                                (vec![sn.clone()], vals.clone(), *comp)
                                            })
                                            .unwrap_or_else(|| (vec![sname], Map::new(), false));
                                        initializations.push(InitState {
                                            struct_names,
                                            function: inst.base_name.clone(),
                                            lock: lock.clone(),
                                            values,
                                            complete,
                                            span: Some(pos.clone()),
                                        });
                                    } else {
                                        initializations.push(InitState {
                                            struct_names: vec![],
                                            function: inst.base_name.clone(),
                                            lock: lock.clone(),
                                            values: Map::new(),
                                            complete: false,
                                            span: Some(pos.clone()),
                                        });
                                    }
                                }
                                if body.local_decls[destination.local]
                                    .ty
                                    .to_string()
                                    .contains("Mutex<bool>")
                                {
                                    if let Some(v) = args.first().and_then(|a| constant(&a.node)) {
                                        bool_initial.insert(lock, v);
                                    }
                                } else if kind == LockKind::Mutex
                                    && let Some(v) = args.first().and_then(|a| constant(&a.node))
                                {
                                    numeric_initial.insert(lock, v);
                                }
                            }
                            LockMethod::Lock | LockMethod::Read | LockMethod::Write => {
                                let rw = kind == LockKind::RwLock;
                                if binding_dyn {
                                    facts.soundness_boundary.alias_complete = false;
                                }
                                let r = binding.unwrap_or_else(|| {
                                    if inst.reachable_from_main {
                                        facts.soundness_boundary.alias_complete = false;
                                    }
                                    if rw { "rwlock".into() } else { "mutex".into() }
                                });
                                kinds.insert(r.clone(), if rw { "RwLock" } else { "Mutex" });
                                if held.contains_key(&r) {
                                    unsupported(&mut facts, "nested_same_guard", &pos);
                                }
                                lock_ids.insert(bid, r.clone());
                                resources.insert(r.clone());
                                aliases.insert(destination.local, r.clone());
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                if primitives::is_direct_lock_guard_lib(lib) {
                                    changes.entry(bid).or_default().push((r.clone(), true));
                                    held.insert(r.clone(), pos.clone());
                                    emit!(
                                        json!({"kind":lock_acquire_kind(kind, method),"resource":r}),
                                        &pos,
                                    );
                                } else {
                                    let by_try = t.successors().next().is_some_and(|i| {
                                        matches!(
                                            body.basic_blocks[i].terminator().kind,
                                            TerminatorKind::Call { destination, .. }
                                                if conditional.contains_key(&destination.local)
                                        )
                                    });
                                    if conditional.contains_key(&destination.local) || by_try {
                                        deferred.insert(destination.local);
                                        pending_lock_kind.insert(destination.local, (kind, method));
                                    } else {
                                        changes.entry(bid).or_default().push((r.clone(), true));
                                        held.insert(r.clone(), pos.clone());
                                        emit!(
                                            json!({"kind":lock_acquire_kind(kind, method),"resource":r}),
                                            &pos,
                                        );
                                    }
                                }
                            }
                            LockMethod::TryLock | LockMethod::TryRead | LockMethod::TryWrite => {
                                let rw = kind == LockKind::RwLock;
                                if binding_dyn {
                                    facts.soundness_boundary.alias_complete = false;
                                }
                                let r = binding.unwrap_or_else(|| {
                                    if inst.reachable_from_main {
                                        facts.soundness_boundary.alias_complete = false;
                                    }
                                    if rw { "rwlock".into() } else { "mutex".into() }
                                });
                                kinds.insert(r.clone(), if rw { "RwLock" } else { "Mutex" });
                                lock_ids.insert(bid, r.clone());
                                resources.insert(r.clone());
                                aliases.insert(destination.local, r.clone());
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                                effects.sync_effects.insert(path.clone());
                                deferred.insert(destination.local);
                                pending_lock_kind.insert(destination.local, (kind, method));
                            }
                        },
                        Some(PrimitiveOp::TryBranch | PrimitiveOp::TryFromResidual) => {
                            if let Some(a) = arg {
                                if let Some(r) = deferred_sem.get(&a).cloned() {
                                    deferred_sem.insert(destination.local, r);
                                    deferred.insert(destination.local);
                                } else if let Some(pk) = pending_lock_kind.get(&a).copied() {
                                    pending_lock_kind.insert(destination.local, pk);
                                    deferred.insert(destination.local);
                                }
                                if conditional.contains_key(&destination.local)
                                    && let Some(r) = binding
                                {
                                    aliases.insert(destination.local, r);
                                }
                            }
                        }
                        Some(PrimitiveOp::CheckedArith) => {
                            // Arithmetic is tracked separately in the guarded section.
                        }
                        Some(PrimitiveOp::Drop) => {
                            if let Some(p) = arg_place {
                                let drop_ty = p.ty(body, tcx).ty.to_string();
                                if let Some(sr) = sem_permits.remove(&p.local) {
                                    drop_sem = Some(sr);
                                } else if primitives::classify_guard_type(&drop_ty)
                                    == Some(primitives::GuardKind::SemaphorePermit)
                                    && let Some(sr) = aliases.get(&p.local).cloned()
                                {
                                    drop_sem = Some(sr);
                                } else if primitives::is_guard_or_lock_result_ty(&drop_ty) {
                                    drop = binding;
                                }
                            }
                        }
                        Some(PrimitiveOp::Deref | PrimitiveOp::TransparentWrapper) => {
                            let is_unwrap = path.ends_with("::unwrap") || path.ends_with("::expect");
                            if is_unwrap {
                                effects.may_panic = true;
                            }
                            if let Some(a) = arg
                                && is_unwrap
                            {
                                if let Some(sr) = deferred_sem.remove(&a) {
                                    sem_permits.insert(destination.local, sr.clone());
                                    aliases.insert(destination.local, sr.clone());
                                    emit!(
                                        json!({"kind":"semaphore_acquire","resource":sr,"count":1}),
                                        &pos,
                                    );
                                } else if let Some((lk, lm)) = pending_lock_kind.remove(&a)
                                    && matches!(
                                        lm,
                                        LockMethod::TryLock
                                            | LockMethod::TryRead
                                            | LockMethod::TryWrite
                                    )
                                    && let Some(r) = binding.clone()
                                {
                                    held.insert(r.clone(), pos.clone());
                                    changes.entry(bid).or_default().push((r.clone(), true));
                                    lock_ids.entry(bid).or_insert_with(|| r.clone());
                                    aliases.insert(destination.local, r.clone());
                                    emit!(
                                        json!({"kind":lock_acquire_kind(lk, lm),"resource":r}),
                                        &pos,
                                    );
                                } else if let Some(r) = binding {
                                    aliases.insert(destination.local, r);
                                }
                            } else if let Some(r) = binding {
                                aliases.insert(destination.local, r);
                            }
                        }
                        None if is_poison_recover_call(tcx, &path, args, body, destination.local) => {
                            if let Some(a) = arg {
                                if let Some((lk, lm)) = pending_lock_kind.remove(&a)
                                    && matches!(
                                        lm,
                                        LockMethod::TryLock
                                            | LockMethod::TryRead
                                            | LockMethod::TryWrite
                                    )
                                    && let Some(r) = binding.clone()
                                {
                                    held.insert(r.clone(), pos.clone());
                                    changes.entry(bid).or_default().push((r.clone(), true));
                                    lock_ids.entry(bid).or_insert_with(|| r.clone());
                                    aliases.insert(destination.local, r.clone());
                                    emit!(
                                        json!({"kind":lock_acquire_kind(lk, lm),"resource":r}),
                                        &pos,
                                    );
                                } else if let Some(r) = binding {
                                    aliases.insert(destination.local, r);
                                }
                            } else if let Some(r) = binding {
                                aliases.insert(destination.local, r);
                            }
                        }
                        Some(PrimitiveOp::ArcNew | PrimitiveOp::ArcClone | PrimitiveOp::BoxNew) => {
                            if let Some(r) = binding {
                                aliases.insert(destination.local, r);
                            }
                        }
                        None if callee.is_local() => {
                            let target = inst
                                .call_targets
                                .get(&bid)
                                .cloned()
                                .unwrap_or_else(|| role(&path));
                            let base_target = inst
                                .call_base_names
                                .get(&bid)
                                .cloned()
                                .unwrap_or_else(|| role(&path));
                            calls
                                .entry(n.clone())
                                .or_default()
                                .push((target.clone(), pos.clone()));
                            purity_calls
                                .entry(n.clone())
                                .or_default()
                                .push((base_target, pos.clone()));
                            local_call_sites.push((bid, target.clone()));
                            emit!(json!({"kind":"call","func":target}), &pos);
                        }
                        None => {
                            if path.contains("::sync::") || path.contains("::thread::") {
                                effects.sync_effects.insert(path.clone());
                                sync_sites.push((n.clone(), path.clone(), pos.clone()));
                            }
                            unsupported(&mut facts, &path, &pos);
                        }
                    }
                }
                TerminatorKind::Drop { place, .. } => {
                    let drop_ty = place.ty(body, tcx).ty.to_string();
                    if let Some(sr) = sem_permits.remove(&place.local) {
                        drop_sem = Some(sr);
                    } else if primitives::classify_guard_type(&drop_ty)
                        == Some(primitives::GuardKind::SemaphorePermit)
                        && let Some(sr) = aliases.get(&place.local).cloned()
                    {
                        drop_sem = Some(sr);
                    } else if !conditional.contains_key(&place.local)
                        && !deferred.contains(&place.local)
                        && primitives::is_guard_or_lock_result_ty(&drop_ty)
                        && let Some(r) = aliases.get(&place.local)
                        && matches!(kinds.get(r), Some(&"Mutex" | &"RwLock"))
                    {
                        drop = Some(r.clone());
                    }
                }
                TerminatorKind::SwitchInt { discr, .. } => {
                    if let Some(p) = operand(discr)
                        && let Some(from) = dependencies.get(&p.local)
                    {
                        decisions.extend(from.iter().cloned());
                    }
                }
                TerminatorKind::Assert { .. } => effects.may_panic = true,
                TerminatorKind::Return => {
                    if !scope_handles.is_empty() {
                        for (_, h) in &scope_handles {
                            if !explicitly_joined.contains(h) {
                                emit!(json!({"kind":"join","handle":h}), &pos);
                            }
                        }
                    }
                    emit!(json!({"kind":"return"}), &pos);
                    emitted_own_flow = true;
                }
                TerminatorKind::Unreachable | TerminatorKind::Goto { .. } => {}
                _ => unsupported(&mut facts, "unmodeled_terminator", &pos),
            }

            if let Some(sr) = drop_sem {
                emit!(
                    json!({"kind":"semaphore_release","resource":sr,"count":1}),
                    &pos,
                );
            }
            if let Some(r) = drop {
                changes.entry(bid).or_default().push((r.clone(), false));
                held.remove(&r);
                released.insert(r.clone(), pos.clone());
                emit!(
                    json!({"kind":if kinds.get(&r)==Some(&"RwLock"){"rwlock_unlock"}else{"mutex_unlock"},"resource":r}),
                    &pos,
                );
            }
            if emitted_own_flow {
                continue;
            }

            // Each MIR block has one explicit transfer, including fallthrough.
            let mut successors = t
                .successors()
                .filter(|j| {
                    !body.basic_blocks[*j].is_cleanup
                        && !matches!(
                            body.basic_blocks[*j].terminator().kind,
                            TerminatorKind::Unreachable
                        )
                })
                .collect::<Vec<_>>();
            successors.dedup();
            if let TerminatorKind::SwitchInt { discr, targets } = &t.kind
                && successors.len() > 1
            {
                let mut guard = operand(discr)
                    .and_then(|p| bool_reads.get(&p.local))
                    .cloned();
                let mut yes = targets.target_for_value(1);
                let mut no = targets.target_for_value(0);
                if let Some(x) = operand(discr).and_then(|p| int_reads.get(&p.local))
                    && targets.iter().count() == 1
                    && let Some((v, dest)) = targets.iter().next()
                {
                    guard = Some(format!("{x} == {v}"));
                    yes = dest;
                    no = targets.otherwise();
                }
                let target = |i: BasicBlock| format!("{i:?}");
                if let Some(key) = guard {
                    emit!(
                        json!({"kind":"branch","cond":key,"then":target(yes),"else":target(no)}),
                        &pos,
                    );
                } else {
                    for (idx, successor) in successors.iter().enumerate().take(successors.len() - 1)
                    {
                        let next = if idx + 2 == successors.len() {
                            target(successors[idx + 1])
                        } else {
                            format!("{bid:?}_{}", line.get() + 1)
                        };
                        emit!(
                            json!({"kind":"branch","nondeterministic":true,"cond":"0 == 0","then":target(*successor),"else":next}),
                            &pos,
                        );
                    }
                }
            } else if let Some(j) = successors.first() {
                emit!(json!({"kind":"goto","target":format!("{j:?}")}), &pos)
            } else {
                emit!(json!({"kind":"return"}), &pos)
            }
        }

        // Definite locksets meet by intersection; may-held locksets join by union
        // so `try_lock` branches never produce false `unresolved_guard_drop`.
        let mut ins = Map::from([(START_BLOCK, Set::<String>::new())]);
        let mut may_ins = Map::from([(START_BLOCK, Set::<String>::new())]);
        let mut pending = vec![START_BLOCK];
        while let Some(b) = pending.pop() {
            let mut state = ins[&b].clone();
            let mut may_state = may_ins[&b].clone();
            if let Some(evts) = changes.get(&b) {
                for (r, acquire) in evts {
                    if *acquire {
                        state.insert(r.clone());
                        may_state.insert(r.clone());
                    } else {
                        state.remove(r);
                        may_state.remove(r);
                    }
                }
            }
            for succ in body.basic_blocks[b].terminator().successors() {
                if body.basic_blocks[succ].is_cleanup {
                    continue;
                }
                let meet = ins.get(&succ).map_or_else(
                    || state.clone(),
                    |old| old.intersection(&state).cloned().collect(),
                );
                let join: Set<String> = may_ins
                    .get(&succ)
                    .map_or_else(|| may_state.clone(), |old| old.union(&may_state).cloned().collect());
                if ins.get(&succ) != Some(&meet) || may_ins.get(&succ) != Some(&join) {
                    ins.insert(succ, meet);
                    may_ins.insert(succ, join);
                    pending.push(succ);
                }
            }
        }

        // Check conditional scope spawns: every unjoined scope handle must have been spawned
        // along all paths reaching every `Return` block.
        if !scope_handles.is_empty() {
            let unjoined: Set<String> = scope_handles
                .iter()
                .map(|(_, h)| h.clone())
                .filter(|h| !explicitly_joined.contains(h))
                .collect();
            if !unjoined.is_empty() {
                let mut must_spawned = Map::from([(START_BLOCK, Set::<String>::new())]);
                let mut sp_pending = vec![START_BLOCK];
                while let Some(b) = sp_pending.pop() {
                    let mut st = must_spawned[&b].clone();
                    for (sbid, h) in &scope_handles {
                        if *sbid == b {
                            st.insert(h.clone());
                        }
                    }
                    for succ in body.basic_blocks[b].terminator().successors() {
                        if body.basic_blocks[succ].is_cleanup {
                            continue;
                        }
                        let meet = must_spawned.get(&succ).map_or_else(
                            || st.clone(),
                            |old| old.intersection(&st).cloned().collect(),
                        );
                        if must_spawned.get(&succ) != Some(&meet) {
                            must_spawned.insert(succ, meet);
                            sp_pending.push(succ);
                        }
                    }
                }
                for (bid, bb) in body
                    .basic_blocks
                    .iter_enumerated()
                    .filter(|(_, b)| !b.is_cleanup)
                {
                    if matches!(bb.terminator().kind, TerminatorKind::Return)
                        && let Some(ms) = must_spawned.get(&bid)
                    {
                        for h in &unjoined {
                            if !ms.contains(h) {
                                facts.soundness_boundary.color_complete = false;
                            }
                        }
                    }
                }
            }
        }

        for (cbid, callee_name) in local_call_sites {
            let mut held_at_call = ins.get(&cbid).cloned().unwrap_or_default();
            if let Some(evts) = changes.get(&cbid) {
                for (r, acquire) in evts {
                    if *acquire {
                        held_at_call.insert(r.clone());
                    } else {
                        held_at_call.remove(r);
                    }
                }
            }
            call_held_edges.push((n.clone(), callee_name, held_at_call));
        }
        for (bid, index) in sites {
            all_o3_sites.push((n.clone(), bid, index));
        }
        inst_ins.insert(n.clone(), ins.clone());
        let mut unresolved_drop = false;
        for (bid, bb) in body
            .basic_blocks
            .iter_enumerated()
            .filter(|(_, b)| !b.is_cleanup)
        {
            if matches!(bb.terminator().kind, TerminatorKind::Return)
                && let Some(mut st) = may_ins.get(&bid).cloned()
            {
                if let Some(evts) = changes.get(&bid) {
                    for (r, acquire) in evts {
                        if *acquire {
                            st.insert(r.clone());
                        } else {
                            st.remove(r);
                        }
                    }
                }
                if !st.is_empty() {
                    unresolved_drop = true;
                }
            }
        }
        if unresolved_drop {
            unsupported(&mut facts, "unresolved_guard_drop", &span(tcx, body.span));
        }

        for (start, r) in &lock_ids {
            if ins.get(start).is_some_and(Set::is_empty) {
                sections.push(crate::section::extract(tcx, d, body, *start, &n, r, &lock_ids));
            }
        }

        // Resolve block labels to stable statement IDs after expansion.
        let ids = ops
            .iter()
            .enumerate()
            .map(|(i, o)| (o["sid"].as_str().unwrap().to_owned(), format!("s{i}")))
            .collect::<Map<_, _>>();
        for op in &mut ops {
            let old = op["sid"].as_str().unwrap();
            let new = &ids[old];
            if let Some(v) = locations.remove(&format!("main::{n}::{old}")) {
                locations.insert(format!("main::{n}::{new}"), v);
            }
            op["sid"] = json!(new);
            for key in ["target", "then", "else"] {
                if let Some(dest) = op[key].as_str()
                    && let Some(id) = ids.get(dest)
                {
                    op[key] = json!(id);
                }
            }
        }
        functions.push(json!({"name":n,"kind":"normal","locals":locals,"body":ops}));
        facts.effects.insert(n, effects);
    }

    // Interprocedural must-held lockset propagation across local call edges.
    // A lock is definitely held on entry to a callee only if EVERY call site
    // reaching it holds that lock (meet by intersection).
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

    if let Some(map) = map {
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
                    pos.file.replace('\\', "/").ends_with(&file)
                        && (line..=end_line).contains(&pos.line)
                })
                .count();
            if observed == 0
                && steps
                    .iter()
                    .any(|v| v.as_str().is_some_and(|v| !v.contains("seq_hole(")))
            {
                let hole_id = hole["id"].as_str().unwrap_or("unknown");
                unsupported(
                    &mut facts,
                    &format!("unresolved_anchor_protocol:{hole_id}"),
                    &SourceSpan {
                        file,
                        line,
                        col: 1,
                        end_line,
                        end_col: 1,
                    },
                );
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
                let mut queue = std::collections::VecDeque::new();
                for (caller, site) in &unsafe_sites {
                    if inside(site) {
                        queue.push_back((vec![caller.clone()], site.clone()));
                    }
                }
                if protocol
                    && let Some(steps) = declared
                {
                    for f in &functions {
                        let caller = f["name"].as_str().unwrap();
                        for op in f["body"].as_array().into_iter().flatten() {
                            let Some(resource) = op
                                .get("resource")
                                .or(op.get("channel"))
                                .or(op.get("condvar"))
                                .and_then(Value::as_str)
                            else {
                                continue;
                            };
                            let kind = op["kind"].as_str().unwrap();
                            if matches!(kind, "read_shared" | "write_shared") {
                                continue;
                            }
                            let site = &locations
                                [&format!("main::{caller}::{}", op["sid"].as_str().unwrap())];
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

                for (caller, edges) in &purity_calls {
                    for (callee, site) in edges {
                        if inside(site) {
                            queue.push_back((vec![caller.clone(), callee.clone()], site.clone()));
                        }
                    }
                }
                for (caller, _, site) in &sync_sites {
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

    for _ in 0..facts.effects.len() {
        let prev = facts.effects.clone();
        for (caller, edges) in &calls {
            let f = facts.effects.get_mut(caller).unwrap();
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

    if !facts.effects.contains_key("main") {
        facts.soundness_boundary.color_complete = false;
    }

    let mut defs: Vec<_> = resources
        .iter()
        .map(|r| {
            let k = kinds[r];
            match k {
                "Barrier" => {
                    let count = barrier_counts.get(r).copied().flatten().unwrap_or(1);
                    if !matches!(barrier_counts.get(r), Some(Some(_))) {
                        unsupported(
                            &mut facts,
                            "unknown_barrier_count",
                            &SourceSpan {
                                file: String::new(),
                                line: 0,
                                col: 0,
                                end_line: 0,
                                end_col: 0,
                            },
                        );
                    }
                    json!({"name":r,"kind":"sync","type":"Barrier","mode":"Sync","count":count})
                }
                "Semaphore" => {
                    let count = semaphore_counts.get(r).copied().flatten().unwrap_or(1);
                    json!({"name":r,"kind":"sync","type":"Semaphore","mode":"Sync","count":count})
                }
                _ => json!({"name":r,"kind":"sync","type":k,"mode":"Sync"}),
            }
        })
        .collect();

    for chan_id in &used_channels {
        if let Some(Some(cap)) = channel_caps.get(chan_id) {
            resources.insert(chan_id.clone());
            defs.push(json!({"name":chan_id,"kind":"sync","type":"Channel","mode":"Sync","base":"Int","capacity":cap}));
        } else {
            facts.soundness_boundary.alias_complete = false;
        }
    }
    if let Some(span) = std_mpsc_used_span {
        // std mpsc disconnection unblocks waiting endpoints. Do not certify
        // protocol properties until endpoint lifetimes have been established.
        unsupported(&mut facts, "channel_disconnect_semantics", &span);
    }

    for (key, boolean) in &atomics {
        let init = atomic_initials.get(key).copied().unwrap_or(0);
        resources.insert(key.clone());
        defs.push(json!({"name":key,"kind":"var","type":"Atomic","base":if *boolean{"Bool"}else{"Int"},"init":if *boolean{json!(init!=0)}else{json!(init)}}));
    }

    let mut protection = vec![];
    for (boolean, locks, initial_map) in [
        (true, &bool_locks, &bool_initial),
        (false, &numeric_locks, &numeric_initial),
    ] {
        for (r, field) in locks {
            let v = if let Some(f) = field {
                match field_initial.get(f).map(Vec::as_slice) {
                    Some([v]) => *v,
                    _ => {
                        facts.soundness_boundary.alias_complete = false;
                        0
                    }
                }
            } else if let Some(v) = initial_map.get(r) {
                *v
            } else {
                facts.soundness_boundary.alias_complete = false;
                0
            };
            let key = format!("ready_{}_{}", r, field.as_deref().unwrap_or("value"));
            resources.insert(key.clone());
            defs.push(json!({"name":key,"kind":"var","type":"Var","base":if boolean{"Bool"}else{"Int"},"init":if boolean{json!(v!=0)}else{json!(v)}}));
            protection.push(json!({"var":key,"lock":r}));
        }
    }

    // Erase a forwarding closure only when it has exactly one callee and
    // no other action. Keep its body and call graph for source diagnostics.
    let mut forwarding = Map::new();
    for f in &functions {
        let Some(role_name) = f["name"].as_str().filter(|k| k.contains("closure_")) else {
            continue;
        };
        let ops = f["body"].as_array().unwrap();
        if ops
            .iter()
            .all(|op| matches!(op["kind"].as_str(), Some("goto" | "return" | "call")))
            && let Some([(callee, _)]) = calls.get(role_name).map(Vec::as_slice)
        {
            forwarding.insert(role_name.to_string(), callee.clone());
        }
    }
    for f in &mut functions {
        for op in f["body"].as_array_mut().unwrap() {
            if op["kind"] == "spawn"
                && let Some(role_name) = op["func"].as_str().and_then(|key| forwarding.get(key))
            {
                op["func"] = json!(role_name);
            }
        }
    }

    let program = serde_json::from_value(json!({
        "program": "mir",
        "version": "3.5.0",
        "entry": "main::main",
        "modules": [{
            "name": "main",
            "provides": {
                "resources": resources,
                "functions": facts.effects.keys().collect::<Vec<_>>()
            },
            "resources": defs,
            "protection": protection,
            "functions": functions
        }]
    }))
    .unwrap();

    SyncIR {
        schema: Schema::V1,
        program,
        facts,
        locations,
        sections,
        initializations,
    }
}
