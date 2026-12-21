//! Compile-time constant folding for `mir-extractor v3`.
//!
//! Evaluates `const` items, associated constants, `const fn`, and promoted
//! scalar references (`promoted[k]`) via `rustc_middle`'s `Const::eval` under
//! `TypingEnv::non_body_analysis`, alongside SSA body constant and pure struct
//! initializer folding for `InitState`.

use crate::primitives::{self, AtomicMethod, BarrierMethod, PrimitiveOp};
use rustc_hir::def::DefKind;
use rustc_hir::def_id::DefId;
use rustc_middle::mir::interpret::{GlobalAlloc, Scalar};
use rustc_middle::mir::*;
use rustc_middle::ty::{self, Ty, TyCtxt};
use std::collections::{BTreeMap as Map, BTreeSet as Set};
use sync_ir::ast::MemoryOrdering;
use sync_ir::sync::{Expr, InitState, SourceSpan};

pub fn operand<'a>(op: &Operand<'a>) -> Option<Place<'a>> {
    match op {
        Operand::Move(p) | Operand::Copy(p) => Some(*p),
        _ => None,
    }
}

pub fn is_scalar_ty(ty: Ty<'_>) -> bool {
    ty.is_bool() || ty.is_integral()
}

fn bits_to_i128(raw: u128, bits: u64, is_signed: bool, is_bool: bool) -> Option<i128> {
    if is_bool {
        return Some(i128::from(raw != 0));
    }
    if is_signed {
        if bits == 0 || bits > 128 {
            return None;
        }
        let shift = 128 - bits;
        Some(((raw << shift) as i128) >> shift)
    } else {
        raw.try_into().ok()
    }
}

fn read_alloc_int(bytes: &[u8], little_endian: bool) -> Option<u128> {
    if bytes.is_empty() || bytes.len() > 16 {
        return None;
    }
    let mut buf = [0u8; 16];
    if little_endian {
        buf[..bytes.len()].copy_from_slice(bytes);
        Some(u128::from_le_bytes(buf))
    } else {
        buf[16 - bytes.len()..].copy_from_slice(bytes);
        Some(u128::from_be_bytes(buf))
    }
}

/// Evaluate a scalar MIR `Operand::Constant` (including unevaluated `const`
/// items, associated consts, and promoted scalar references) to `i128`.
pub fn eval_operand_i128<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    op: &Operand<'tcx>,
) -> Option<i128> {
    let Operand::Constant(c) = op else {
        return None;
    };
    let raw_ty = op.ty(body, tcx);
    let ty = raw_ty.peel_refs();
    if !ty.is_integral() && !ty.is_bool() {
        return None;
    }
    let is_ref = raw_ty.is_ref();
    if !is_ref && let Some(scalar) = c.const_.try_to_scalar_int() {
        return bits_to_i128(
            scalar.to_bits(scalar.size()),
            scalar.size().bits(),
            ty.is_signed(),
            ty.is_bool(),
        );
    }
    let typing_env = ty::TypingEnv::non_body_analysis(tcx, def_id);
    let val = c.const_.eval(tcx, typing_env, c.span).ok()?;
    if !is_ref && let Some(scalar) = val.try_to_scalar_int() {
        return bits_to_i128(
            scalar.to_bits(scalar.size()),
            scalar.size().bits(),
            ty.is_signed(),
            ty.is_bool(),
        );
    }
    if is_ref
        && let Some(Scalar::Ptr(ptr, _)) = val.try_to_scalar()
        && let GlobalAlloc::Memory(alloc) = tcx.global_alloc(ptr.provenance.alloc_id())
    {
        let size = ty.primitive_size(tcx);
        let start = ptr.prov_and_relative_offset().1.bytes() as usize;
        let len = size.bytes() as usize;
        let end = start.checked_add(len)?;
        let bytes = alloc
            .inner()
            .inspect_with_uninit_and_ptr_outside_interpreter(start..end);
        let little = matches!(tcx.sess.target.endian, rustc_abi::Endian::Little);
        let raw = read_alloc_int(bytes, little)?;
        return bits_to_i128(raw, size.bits(), ty.is_signed(), ty.is_bool());
    }
    None
}

/// Evaluate a scalar constant operand to `i64`.
pub fn eval_operand_i64<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    op: &Operand<'tcx>,
) -> Option<i64> {
    let v = eval_operand_i128(tcx, def_id, body, op)?;
    i64::try_from(v).ok()
}

/// Evaluate a scalar constant operand to a `sync_ir::sync::Expr`.
pub fn eval_operand_expr<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    op: &Operand<'tcx>,
) -> Option<Expr> {
    let ty = op.ty(body, tcx).peel_refs();
    let v = eval_operand_i128(tcx, def_id, body, op)?;
    if ty.is_bool() {
        Some(Expr::Bool(v != 0))
    } else if ty.is_integral() {
        Some(Expr::Int(v))
    } else {
        None
    }
}

/// Resolve an operand to `i64`, consulting folded SSA `const_locals` first.
pub fn eval_local_or_operand_i64<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    op: &Operand<'tcx>,
    const_locals: &Map<Local, Expr>,
) -> Option<i64> {
    if let Some(v) = eval_operand_i64(tcx, def_id, body, op) {
        return Some(v);
    }
    let p = operand(op)?;
    if !p.projection.is_empty() {
        return None;
    }
    match const_locals.get(&p.local)? {
        Expr::Int(v) => i64::try_from(*v).ok(),
        Expr::Bool(b) => Some(i64::from(*b)),
        _ => None,
    }
}

/// Parse a `std::sync::atomic::Ordering` variant name into [`MemoryOrdering`].
pub fn parse_ordering_name(name: &str) -> Option<MemoryOrdering> {
    match name {
        "Relaxed" => Some(MemoryOrdering::Relaxed),
        "Acquire" => Some(MemoryOrdering::Acquire),
        "Release" => Some(MemoryOrdering::Release),
        "AcqRel" => Some(MemoryOrdering::AcqRel),
        "SeqCst" => Some(MemoryOrdering::SeqCst),
        _ => None,
    }
}

/// Resolve an atomic `Ordering` operand from tracked locals or constant items.
pub fn eval_ordering_operand<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    op: &Operand<'tcx>,
    orderings: &Map<Local, MemoryOrdering>,
) -> Option<MemoryOrdering> {
    if let Some(p) = operand(op)
        && p.projection.is_empty()
        && let Some(&ord) = orderings.get(&p.local)
    {
        return Some(ord);
    }
    let Operand::Constant(c) = op else {
        return None;
    };
    let ty = op.ty(body, tcx);
    let adt = ty.ty_adt_def()?;
    if tcx.item_name(adt.did()).as_str() != "Ordering" {
        return None;
    }
    let typing_env = ty::TypingEnv::non_body_analysis(tcx, def_id);
    let val = c.const_.eval(tcx, typing_env, c.span).ok()?;
    let discr = val.try_to_scalar_int()?.to_bits(val.try_to_scalar_int()?.size());
    for (vidx, variant) in adt.variants().iter_enumerated() {
        if adt.discriminant_for_variant(tcx, vidx).val == discr {
            return parse_ordering_name(variant.name.as_str());
        }
    }
    None
}

/// Collect `Ordering` assignments and propagate them across `Use`/`Copy`/`Move`.
pub fn collect_orderings<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
) -> Map<Local, MemoryOrdering> {
    let mut orderings = Map::new();
    for _ in 0..4 {
        let mut changed = false;
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                let StatementKind::Assign(pair) = &stmt.kind else {
                    continue;
                };
                let (dst, rv) = &**pair;
                if !dst.projection.is_empty() {
                    continue;
                }
                let ord = match rv {
                    Rvalue::Aggregate(k, _) => {
                        if let AggregateKind::Adt(id, v, ..) = &**k
                            && tcx.item_name(*id).as_str() == "Ordering"
                        {
                            parse_ordering_name(tcx.adt_def(*id).variant(*v).name.as_str())
                        } else {
                            None
                        }
                    }
                    Rvalue::Use(op, _) => eval_ordering_operand(tcx, def_id, body, op, &orderings),
                    _ => None,
                };
                if let Some(o) = ord
                    && orderings.insert(dst.local, o) != Some(o)
                {
                    changed = true;
                }
            }
        }
        if !changed {
            break;
        }
    }
    orderings
}

/// Evaluate the compile-time initializer of a `static Atomic*` item.
pub fn extract_static_atomic_init<'tcx>(
    tcx: TyCtxt<'tcx>,
    d: DefId,
    is_bool: bool,
) -> Option<i64> {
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
            return args
                .first()
                .and_then(|a| eval_operand_i64(tcx, d, body, &a.node));
        }
        for stmt in &bb.statements {
            if let StatementKind::Assign(pair) = &stmt.kind
                && let Rvalue::Aggregate(_, fields) = &pair.1
                && let Some(op) = fields.iter().next()
                && let Some(v) = eval_operand_i64(tcx, d, body, op)
            {
                return Some(if is_bool { i64::from(v != 0) } else { v });
            }
        }
    }
    None
}

/// Evaluate the compile-time party count of a `static Barrier` item.
pub fn extract_static_barrier_count<'tcx>(tcx: TyCtxt<'tcx>, d: DefId) -> Option<i64> {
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
            return args
                .first()
                .and_then(|a| eval_operand_i64(tcx, d, body, &a.node));
        }
    }
    None
}

struct PureSafety(bool);
impl<'v> rustc_hir::intravisit::Visitor<'v> for PureSafety {
    fn visit_block(&mut self, b: &'v rustc_hir::Block<'v>) {
        if matches!(
            b.rules,
            rustc_hir::BlockCheckMode::UnsafeBlock(rustc_hir::UnsafeSource::UserProvided)
        ) {
            self.0 = true;
            return;
        }
        rustc_hir::intravisit::walk_block(self, b);
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
enum ConstValue {
    Scalar(Expr),
    Struct(String, Map<String, Expr>, bool),
}

fn eval_scalar_binop(op: BinOp, a: &Expr, b: &Expr) -> Option<(Expr, Option<bool>)> {
    match (a, b) {
        (Expr::Int(x), Expr::Int(y)) => match op {
            BinOp::AddWithOverflow | BinOp::Add => {
                let (r, ov) = x.overflowing_add(*y);
                Some((Expr::Int(r), Some(ov)))
            }
            BinOp::SubWithOverflow | BinOp::Sub => {
                let (r, ov) = x.overflowing_sub(*y);
                Some((Expr::Int(r), Some(ov)))
            }
            BinOp::MulWithOverflow | BinOp::Mul => {
                let (r, ov) = x.overflowing_mul(*y);
                Some((Expr::Int(r), Some(ov)))
            }
            BinOp::Eq => Some((Expr::Bool(x == y), None)),
            BinOp::Ne => Some((Expr::Bool(x != y), None)),
            BinOp::Lt => Some((Expr::Bool(x < y), None)),
            BinOp::Le => Some((Expr::Bool(x <= y), None)),
            BinOp::Gt => Some((Expr::Bool(x > y), None)),
            BinOp::Ge => Some((Expr::Bool(x >= y), None)),
            _ => None,
        },
        (Expr::Bool(x), Expr::Bool(y)) => match op {
            BinOp::Eq => Some((Expr::Bool(x == y), None)),
            BinOp::Ne => Some((Expr::Bool(x != y), None)),
            BinOp::BitAnd => Some((Expr::Bool(*x && *y), None)),
            BinOp::BitOr => Some((Expr::Bool(*x || *y), None)),
            _ => None,
        },
        _ => None,
    }
}

fn eval_pure_constructor<'tcx>(
    tcx: TyCtxt<'tcx>,
    callee: DefId,
    arg_vals: &[ConstValue],
    depth: usize,
) -> Option<ConstValue> {
    if depth >= 3 || !callee.is_local() {
        return None;
    }
    if !matches!(tcx.def_kind(callee), DefKind::Fn | DefKind::AssocFn) {
        return None;
    }
    if tcx.fn_sig(callee).skip_binder().safety().is_unsafe() {
        return None;
    }
    if let Some(lid) = callee.as_local()
        && let Some(hir) = tcx.hir_maybe_body_owned_by(lid)
    {
        use rustc_hir::intravisit::Visitor;
        let mut s = PureSafety(false);
        s.visit_body(hir);
        if s.0 {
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
        if let Some(e) = eval_operand_expr(tcx, callee, body, op) {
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
                    let (ConstValue::Scalar(a), ConstValue::Scalar(b)) =
                        (resolve_op(&args.0, &env)?, resolve_op(&args.1, &env)?)
                    else {
                        return None;
                    };
                    let (res, ov) = eval_scalar_binop(*op, &a, &b)?;
                    env.insert(dst.local, ConstValue::Scalar(res));
                    if let Some(flag) = ov {
                        overflow_flags.insert(dst.local, flag);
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
                    overflow_flags.get(&p.local).copied().unwrap_or(false) == *expected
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

/// Fold SSA scalar locals (including `const` items and arithmetic) and struct
/// initializer aggregates within `body`.
pub fn collect_body_inits<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
) -> (
    Map<Local, Expr>,
    Map<Local, (String, Map<String, Expr>, bool)>,
) {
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
                    Rvalue::Ref(_, BorrowKind::Mut { .. }, p)
                    | Rvalue::RawPtr(RawPtrKind::Mut, p) => {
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
                let resolve_scalar = |op: &Operand<'tcx>, cl: &Map<Local, Expr>| -> Option<Expr> {
                    eval_operand_expr(tcx, def_id, body, op).or_else(|| {
                        operand(op)
                            .filter(|p| p.projection.is_empty())
                            .and_then(|p| cl.get(&p.local).cloned())
                    })
                };
                match rv {
                    Rvalue::Use(op, _) | Rvalue::Cast(_, op, _) => {
                        if let Some(expr) = resolve_scalar(op, &const_locals)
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
                        if let Some(Expr::Int(v)) = resolve_scalar(op, &const_locals)
                            && let Some(neg) = v.checked_neg()
                            && const_locals.get(&dst.local) != Some(&Expr::Int(neg))
                        {
                            const_locals.insert(dst.local, Expr::Int(neg));
                            changed = true;
                        }
                    }
                    Rvalue::BinaryOp(op, pair) => {
                        if let (Some(a), Some(b)) = (
                            resolve_scalar(&pair.0, &const_locals),
                            resolve_scalar(&pair.1, &const_locals),
                        ) && let Some((res, ov)) = eval_scalar_binop(*op, &a, &b)
                            && ov != Some(true)
                            && const_locals.get(&dst.local) != Some(&res)
                        {
                            const_locals.insert(dst.local, res);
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
                                    if let Some(expr) = resolve_scalar(v, &const_locals) {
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
                    if let Some(e) = eval_operand_expr(tcx, def_id, body, &a.node).or_else(|| {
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

/// Lower a non-`new` atomic primitive call into typed `Op::Atomic*` statements,
/// preserving exact `MemoryOrdering` and keeping runtime/loop-cycle operands finite.
#[allow(clippy::too_many_arguments)]
pub fn lower_atomic_call<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    bid: BasicBlock,
    method: AtomicMethod,
    callee_path: &str,
    args: &[rustc_span::Spanned<Operand<'tcx>>],
    destination: Place<'tcx>,
    resource: String,
    binding_dyn: bool,
    pos: &SourceSpan,
    cur_lbl: &str,
    line: &mut usize,
    fb: &mut crate::protocol_lower::FnBuilder,
    const_locals: &Map<Local, Expr>,
    orderings: &Map<Local, MemoryOrdering>,
    atomics: &mut Map<String, bool>,
    effects: &mut sync_ir::sync::Effects,
    facts: &mut sync_ir::sync::MirFacts,
) {
    use sync_ir::ast::Op;
    use sync_ir::sync::UnmodeledOp;

    if binding_dyn {
        facts.soundness_boundary.alias_complete = false;
    }
    let boolean = primitives::is_atomic_bool_ty(&args[0].node.ty(body, tcx).to_string());
    atomics.insert(resource.clone(), boolean);
    let ord = |ix: usize| {
        args.get(ix)
            .and_then(|a| eval_ordering_operand(tcx, def_id, body, &a.node, orderings))
    };
    let in_cycle = crate::containers::block_in_any_cycle(body, bid);
    let val = |ix: usize| {
        args.get(ix)
            .and_then(|a| eval_local_or_operand_i64(tcx, def_id, body, &a.node, const_locals))
            .map(|v| {
                if boolean {
                    (v != 0).to_string()
                } else {
                    v.to_string()
                }
            })
    };
    let dst = format!("atomic_result_{}", destination.local.as_usize());
    if method != AtomicMethod::Store {
        if boolean {
            fb.add_bool_local(&dst, false);
        } else {
            fb.add_int_local(&dst, 0);
        }
    }
    let r = resource;
    match method {
        AtomicMethod::Load if ord(1).is_some() => {
            fb.emit_at(cur_lbl, line, Op::AtomicLoad { resource: r, dst, ordering: ord(1) }, pos, None);
        }
        AtomicMethod::Store if ord(2).is_some() => {
            let value = val(1).unwrap_or_else(|| if boolean { "true".into() } else { r.clone() });
            fb.emit_at(cur_lbl, line, Op::AtomicStore { resource: r, value, ordering: ord(2) }, pos, None);
        }
        AtomicMethod::FetchAdd
        | AtomicMethod::FetchSub
        | AtomicMethod::FetchAnd
        | AtomicMethod::FetchOr
        | AtomicMethod::FetchXor
        | AtomicMethod::FetchMax
        | AtomicMethod::FetchMin
            if ord(2).is_some() =>
        {
            let des = match (method, in_cycle, val(1)) {
                (AtomicMethod::FetchAdd, false, Some(v)) if !boolean => format!("{r} + {v}"),
                (AtomicMethod::FetchSub, false, Some(v)) if !boolean => format!("{r} - {v}"),
                _ => r.clone(),
            };
            fb.emit_at(cur_lbl, line, Op::AtomicCas { resource: r.clone(), expected: r, desired: des, dst, ordering: ord(2) }, pos, None);
        }
        AtomicMethod::Swap if ord(2).is_some() => {
            let des = val(1).unwrap_or_else(|| r.clone());
            fb.emit_at(cur_lbl, line, Op::AtomicCas { resource: r.clone(), expected: r, desired: des, dst, ordering: ord(2) }, pos, None);
        }
        AtomicMethod::CompareExchange | AtomicMethod::CompareExchangeWeak
            if ord(3).is_some() && ord(4).is_some() =>
        {
            let tag = if method == AtomicMethod::CompareExchangeWeak { "compare_exchange_weak" } else { "compare_exchange" };
            effects.sync_effects.insert(format!("{tag}_failure_{r}_{:?}", ord(4).unwrap()));
            let exp = val(1).unwrap_or_else(|| r.clone());
            let des = val(2).unwrap_or_else(|| r.clone());
            if method == AtomicMethod::CompareExchangeWeak || ord(4) != ord(3) {
                let (os, fs, ds) = (format!("{cur_lbl}_co"), format!("{cur_lbl}_cf"), format!("{cur_lbl}_cd"));
                fb.emit_at(cur_lbl, line, Op::Branch { nondeterministic: true, cond: "0 == 0".into(), then: os.clone(), else_target: fs.clone() }, pos, None);
                fb.emit_at(cur_lbl, line, Op::AtomicCas { resource: r.clone(), expected: exp, desired: des, dst: dst.clone(), ordering: ord(3) }, pos, Some(os));
                fb.emit_at(cur_lbl, line, Op::Goto { target: ds.clone() }, pos, None);
                fb.emit_at(cur_lbl, line, Op::AtomicLoad { resource: r, dst, ordering: ord(4) }, pos, Some(fs));
                fb.emit_at(cur_lbl, line, Op::Nop, pos, Some(ds));
            } else {
                fb.emit_at(cur_lbl, line, Op::AtomicCas { resource: r, expected: exp, desired: des, dst, ordering: ord(3) }, pos, None);
            }
        }
        _ => facts.soundness_boundary.unmodeled_ops.push(UnmodeledOp {
            reason: callee_path.into(),
            span: Some(pos.clone()),
        }),
    }
}

/// Build an [`InitState`] record for a `Mutex::new(arg)` / `RwLock::new(arg)` site.
pub fn build_init_state<'tcx>(
    tcx: TyCtxt<'tcx>,
    def_id: DefId,
    body: &Body<'tcx>,
    fn_base: &str,
    lock: &str,
    arg_op: &Operand<'tcx>,
    const_locals: &Map<Local, Expr>,
    struct_inits: &Map<Local, (String, Map<String, Expr>, bool)>,
    pos: SourceSpan,
) -> InitState {
    let arg_ty = arg_op.ty(body, tcx);
    if is_scalar_ty(arg_ty) {
        let key = if lock == "mutex" || lock == "rwlock" {
            "value".to_string()
        } else {
            lock.to_string()
        };
        let resolved = eval_operand_expr(tcx, def_id, body, arg_op).or_else(|| {
            operand(arg_op)
                .filter(|p| p.projection.is_empty())
                .and_then(|p| const_locals.get(&p.local).cloned())
        });
        let (values, complete) = match resolved {
            Some(v) => (Map::from([(key, v)]), true),
            None => (Map::new(), false),
        };
        InitState {
            struct_names: vec![],
            function: fn_base.to_string(),
            lock: lock.to_string(),
            values,
            complete,
            span: Some(pos),
        }
    } else if let Some(adt) = arg_ty.ty_adt_def()
        && adt.is_struct()
    {
        let sname = tcx.item_name(adt.did()).to_string();
        let (struct_names, values, complete) = operand(arg_op)
            .filter(|p| p.projection.is_empty())
            .and_then(|p| struct_inits.get(&p.local))
            .map(|(sn, vals, comp)| (vec![sn.clone()], vals.clone(), *comp))
            .unwrap_or_else(|| (vec![sname], Map::new(), false));
        InitState {
            struct_names,
            function: fn_base.to_string(),
            lock: lock.to_string(),
            values,
            complete,
            span: Some(pos),
        }
    } else {
        InitState {
            struct_names: vec![],
            function: fn_base.to_string(),
            lock: lock.to_string(),
            values: Map::new(),
            complete: false,
            span: Some(pos),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bits_conversion_handles_signed_unsigned_and_bool() {
        assert_eq!(bits_to_i128(0xff, 8, true, false), Some(-1));
        assert_eq!(bits_to_i128(0xff, 8, false, false), Some(255));
        assert_eq!(bits_to_i128(1, 8, false, true), Some(1));
        assert_eq!(bits_to_i128(0, 8, false, true), Some(0));
    }

    #[test]
    fn scalar_binop_folds_and_reports_overflow() {
        assert_eq!(
            eval_scalar_binop(BinOp::AddWithOverflow, &Expr::Int(3), &Expr::Int(4)),
            Some((Expr::Int(7), Some(false)))
        );
        assert_eq!(
            eval_scalar_binop(BinOp::SubWithOverflow, &Expr::Int(10), &Expr::Int(2)),
            Some((Expr::Int(8), Some(false)))
        );
        assert_eq!(
            eval_scalar_binop(BinOp::MulWithOverflow, &Expr::Int(3), &Expr::Int(5)),
            Some((Expr::Int(15), Some(false)))
        );
        assert_eq!(
            eval_scalar_binop(BinOp::AddWithOverflow, &Expr::Int(i128::MAX), &Expr::Int(1)),
            Some((Expr::Int(i128::MIN), Some(true)))
        );
    }

    #[test]
    fn ordering_parser_covers_all_variants() {
        assert_eq!(parse_ordering_name("Relaxed"), Some(MemoryOrdering::Relaxed));
        assert_eq!(parse_ordering_name("Acquire"), Some(MemoryOrdering::Acquire));
        assert_eq!(parse_ordering_name("Release"), Some(MemoryOrdering::Release));
        assert_eq!(parse_ordering_name("AcqRel"), Some(MemoryOrdering::AcqRel));
        assert_eq!(parse_ordering_name("SeqCst"), Some(MemoryOrdering::SeqCst));
        assert_eq!(parse_ordering_name("Other"), None);
    }

    #[test]
    fn read_alloc_int_supports_little_and_big_endian() {
        assert_eq!(read_alloc_int(&[0x03, 0x00, 0x00, 0x00], true), Some(3));
        assert_eq!(read_alloc_int(&[0x00, 0x00, 0x00, 0x03], false), Some(3));
        assert_eq!(read_alloc_int(&[], true), None);
    }
}
