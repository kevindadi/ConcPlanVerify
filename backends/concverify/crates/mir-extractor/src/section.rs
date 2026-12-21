use super::*;
use crate::lower::operand;
use crate::primitives;
use rustc_hir::def_id::DefId;
use rustc_middle::ty;
use std::collections::{BTreeMap as Map, BTreeSet as Set};
use sync_ir::sync::{self as ir, Binary, CriticalSectionIr, ExitKind, Expr, ScalarTy};

const MAX_INLINE_DEPTH: usize = 3;
const MAX_BLOCKS: usize = 256;

#[derive(Clone, Debug)]
enum RefTarget {
    Whole(String),
    Field(String),
}

#[derive(Clone, Default)]
struct State {
    guards: Map<Local, String>,
    /// LockResult / ControlFlow temporaries whose inner guard was already moved out
    /// on the `Ok`/`Continue` edge; dropping the moved-out temporary is a compiler drop-flag no-op.
    moved_lock_results: Set<Local>,
    /// Statically known enum discriminant values on the active control-flow edge
    /// (e.g., drop-elaboration `switchInt(discriminant(lock_result))` inside the `Ok` arm).
    known_discriminants: Map<Local, u128>,
    known_disc_locals: Map<Local, u128>,
    refs: Map<Local, RefTarget>,
    values: Map<Local, Expr>,
    fields: Map<String, Expr>,
    visited: Set<BasicBlock>,
    err: bool,
    err_span: Option<SourceSpan>,
    question: bool,
    checked: Map<Local, Expr>,
    callee_err_spans: Map<Local, SourceSpan>,
    condition: Option<Expr>,
}

#[derive(Clone)]
struct CallerFrame<'tcx> {
    def_id: DefId,
    body: &'tcx Body<'tcx>,
    resume_bb: BasicBlock,
    destination: Local,
    caller_state: State,
}

struct CalleeSafety(bool);
impl<'v> rustc_hir::intravisit::Visitor<'v> for CalleeSafety {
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

struct Builder<'a, 'tcx> {
    tcx: TyCtxt<'tcx>,
    root_body: &'a Body<'tcx>,
    locks: Map<BasicBlock, String>,
    root_param_names: Set<String>,
    section: CriticalSectionIr,
    /// Discriminant locals tracked with lifetimes erased only for ADT lookup via DefId.
    disc_adts: Map<(u32, u32, usize), (Local, DefId)>,
}

fn scalar(t: rustc_middle::ty::Ty<'_>) -> Option<ScalarTy> {
    use ScalarTy::*;
    Some(match t.to_string().as_str() {
        "i8" => I8,
        "u8" => U8,
        "i16" => I16,
        "u16" => U16,
        "i32" => I32,
        "u32" => U32,
        "i64" => I64,
        "u64" => U64,
        "i128" => I128,
        "u128" => U128,
        "isize" => Isize,
        "usize" => Usize,
        "bool" => Bool,
        _ => return None,
    })
}

fn callee_is_pure_safe<'tcx>(tcx: TyCtxt<'tcx>, d: DefId, body: &Body<'tcx>) -> bool {
    if !matches!(
        tcx.def_kind(d),
        rustc_hir::def::DefKind::Fn | rustc_hir::def::DefKind::AssocFn
    ) {
        return false;
    }
    if tcx.fn_sig(d).skip_binder().safety().is_unsafe() {
        return false;
    }
    if let Some(lid) = d.as_local()
        && let Some(hir) = tcx.hir_maybe_body_owned_by(lid)
    {
        use rustc_hir::intravisit::Visitor;
        let mut s = CalleeSafety(false);
        s.visit_body(hir);
        if s.0 {
            return false;
        }
    }
    if body.local_decls.iter().any(|decl| {
        let t = decl.ty.to_string();
        t.contains("*mut ") || t.contains("*const ")
    }) {
        return false;
    }
    true
}

impl<'a, 'tcx> Builder<'a, 'tcx> {
    fn field(&mut self, body: &Body<'tcx>, p: Place<'tcx>, s: &State) -> Option<String> {
        let target = s.refs.get(&p.local)?;
        if p.projection.is_empty() {
            return None;
        }
        let base = body.local_decls[p.local].ty.peel_refs();
        let (key, ty) = match (target, p.projection.last()?) {
            (RefTarget::Field(name), ProjectionElem::Deref) if p.projection.len() == 1 => {
                (name.clone(), base)
            }
            (RefTarget::Whole(lock), ProjectionElem::Deref) if p.projection.len() == 1 => (
                if lock == "mutex" || lock == "rwlock" {
                    "value".into()
                } else {
                    lock.clone()
                },
                base,
            ),
            (RefTarget::Whole(_), ProjectionElem::Field(i, t)) if p.projection.len() == 2 => {
                let adt = base.ty_adt_def()?;
                if !adt.is_struct() || i.as_usize() >= adt.non_enum_variant().fields.len() {
                    return None;
                }
                (adt.non_enum_variant().fields[*i].name.to_string(), *t)
            }
            _ => return None,
        };
        if !matches!(p.projection.last(), Some(ProjectionElem::Deref))
            && self.root_param_names.contains(&key)
        {
            return None;
        }
        self.section.inputs.insert(key.clone(), scalar(ty)?);
        Some(key)
    }

    fn resolve_ref_target(
        &mut self,
        body: &Body<'tcx>,
        p: Place<'tcx>,
        s: &State,
    ) -> Option<RefTarget> {
        if let Some(base) = s.refs.get(&p.local) {
            if p.projection.is_empty() {
                return Some(base.clone());
            }
            if p.projection.len() == 1 && matches!(p.projection[0], ProjectionElem::Deref) {
                return Some(base.clone());
            }
            if let RefTarget::Whole(_) = base
                && p.projection.len() == 2
                && let ProjectionElem::Field(i, t) = p.projection[1]
                && let Some(adt) = body.local_decls[p.local].ty.peel_refs().ty_adt_def()
                && adt.is_struct()
                && i.as_usize() < adt.non_enum_variant().fields.len()
            {
                let key = adt.non_enum_variant().fields[i].name.to_string();
                if !self.root_param_names.contains(&key)
                    && let Some(st) = scalar(t)
                {
                    self.section.inputs.insert(key.clone(), st);
                    return Some(RefTarget::Field(key));
                }
            }
        }
        None
    }

    fn expr(&mut self, body: &Body<'tcx>, op: &Operand<'tcx>, s: &State) -> Option<Expr> {
        if let Operand::Constant(c) = op {
            let v = c.const_.try_to_scalar_int()?;
            let ty = op.ty(body, self.tcx);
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
            return Some(Expr::Int(value));
        }
        let p = operand(op)?;
        if let Some(key) = self.field(body, p, s) {
            return Some(s.fields.get(&key).cloned().unwrap_or(Expr::Pre(key)));
        }
        s.values.get(&p.local).cloned()
    }

    fn limits(&self, ty: rustc_middle::ty::Ty<'tcx>) -> Option<(i128, i128)> {
        if !ty.is_integral() {
            return None;
        }
        let bits = ty.primitive_size(self.tcx).bits();
        if bits >= 128 {
            return None;
        }
        Some(if ty.is_signed() {
            (-(1i128 << (bits - 1)), (1i128 << (bits - 1)) - 1)
        } else {
            (0, (1i128 << bits) - 1)
        })
    }

    fn acquire(&mut self, body: &Body<'tcx>, i: BasicBlock, state: &mut State) -> Option<BasicBlock> {
        let lock = self.locks.get(&i)?.clone();
        if !self.section.locks.contains(&lock) {
            self.section.locks.push(lock.clone());
        }
        let TerminatorKind::Call {
            destination: call_dest,
            target: Some(next),
            ..
        } = body.basic_blocks[i].terminator().kind
        else {
            return None;
        };

        // Direct guard return (`parking_lot::Mutex::lock()`).
        let call_dest_ty = body.local_decls[call_dest.local].ty.to_string();
        let mut guard = if primitives::classify_guard_type(&call_dest_ty).is_some() {
            Some(call_dest.local)
        } else {
            None
        };
        let mut entry = next;

        if guard.is_none()
            && let TerminatorKind::Call {
                ref func,
                ref args,
                destination,
                target: Some(after),
                ..
            } = body.basic_blocks[next].terminator().kind
        {
            let path = self.tcx.def_path_str(func.const_fn_def()?.0);
            if path.ends_with("::expect")
                || path.ends_with("::unwrap")
                || crate::lower::is_poison_recover_call(
                    self.tcx,
                    &path,
                    args,
                    body,
                    destination.local,
                )
            {
                guard = Some(destination.local);
            } else if path.ends_with("::branch") {
                state.moved_lock_results.insert(call_dest.local);
                state.moved_lock_results.insert(destination.local);
            } else {
                return None;
            }
            entry = after;
        }

        if guard.is_none() {
            let TerminatorKind::SwitchInt { ref targets, .. } =
                body.basic_blocks[entry].terminator().kind
            else {
                return None;
            };
            state.moved_lock_results.insert(call_dest.local);
            // Locate the discriminant source local in `entry` so drop elaboration's
            // redundant `switchInt(discriminant(lock_result))` resolves deterministically.
            let disc_src = body.basic_blocks[entry]
                .statements
                .iter()
                .rev()
                .find_map(|st| {
                    if let StatementKind::Assign(pair) = &st.kind
                        && let Rvalue::Discriminant(p) = &pair.1
                        && p.projection.is_empty()
                    {
                        Some(p.local)
                    } else {
                        None
                    }
                })
                .unwrap_or(call_dest.local);
            // Scan all switch arms to locate the arm assigning the guard local
            // (works for `Ok`, `Some`, and `Continue` regardless of discriminant).
            let mut found = None;
            for (disc_val, arm_bb) in targets.iter() {
                if body.basic_blocks[arm_bb].is_cleanup {
                    continue;
                }
                for stmt in &body.basic_blocks[arm_bb].statements {
                    if let StatementKind::Assign(pair) = &stmt.kind
                        && primitives::classify_guard_type(
                            &body.local_decls[pair.0.local].ty.to_string(),
                        )
                        .is_some()
                    {
                        found = Some((Some(disc_val), arm_bb, pair.0.local));
                        break;
                    }
                }
                if found.is_some() {
                    break;
                }
            }
            if found.is_none() {
                let arm_bb = targets.otherwise();
                if !body.basic_blocks[arm_bb].is_cleanup {
                    for stmt in &body.basic_blocks[arm_bb].statements {
                        if let StatementKind::Assign(pair) = &stmt.kind
                            && primitives::classify_guard_type(
                                &body.local_decls[pair.0.local].ty.to_string(),
                            )
                            .is_some()
                        {
                            found = Some((None, arm_bb, pair.0.local));
                            break;
                        }
                    }
                }
            }
            let (disc_val, arm_bb, g_local) = found?;
            if let Some(dv) = disc_val {
                state.known_discriminants.insert(disc_src, dv);
                state.known_discriminants.insert(call_dest.local, dv);
            }
            entry = arm_bb;
            guard = Some(g_local);
        }

        let local = guard?;
        let ty = body.local_decls[local].ty;
        if let rustc_middle::ty::Adt(_, args) = ty.kind()
            && let Some(payload) = args.types().next()
            && let rustc_middle::ty::Adt(def, payload_args) = payload.kind()
        {
            let key = self.tcx.item_name(def.did()).to_string();
            if !self.section.struct_names.contains(&key) {
                self.section.struct_names.push(key);
            }
            // Seed all scalar struct fields into `section.inputs` so read-only fields
            // referenced by domain invariants (e.g. `limit` / `capacity`) stay bound to `Pre(field)`.
            if def.is_struct() {
                for field in &def.non_enum_variant().fields {
                    let fname = field.name.to_string();
                    if !self.root_param_names.contains(&fname)
                        && let Some(st) = scalar(
                            field
                                .ty(self.tcx, *payload_args)
                                .skip_normalization(),
                        )
                    {
                        self.section.inputs.entry(fname).or_insert(st);
                    }
                }
            }
        }
        state.guards.insert(local, lock);
        Some(entry)
    }

    fn push_exit(&mut self, kind: ExitKind, pos: SourceSpan, post: Map<String, Expr>) -> u32 {
        let id = self.section.blocks.len() as u32;
        self.section.blocks.push(ir::Block {
            bindings: vec![],
            next: ir::Terminator::Exit(ir::Exit {
                kind,
                span: Some(pos),
                post,
            }),
        });
        id
    }

    fn walk(
        &mut self,
        cur_def: DefId,
        body: &'tcx Body<'tcx>,
        mut i: BasicBlock,
        mut s: State,
        frames: &[CallerFrame<'tcx>],
    ) -> Option<u32> {
        let index = self.section.blocks.len() as u32;
        if index as usize >= MAX_BLOCKS {
            return None;
        }
        self.section.blocks.push(ir::Block {
            bindings: vec![],
            next: ir::Terminator::Goto(index),
        });
        let dk = crate::points_to::def_key(cur_def);

        loop {
            if !s.visited.insert(i) {
                return None;
            }
            let bb = &body.basic_blocks[i];
            for stmt in &bb.statements {
                let StatementKind::Assign(pair) = &stmt.kind else {
                    continue;
                };
                let (dst, rv) = &**pair;
                let mut skip_value_update = false;
                let val = match rv {
                    Rvalue::Ref(_, _, p) => {
                        if s.guards.contains_key(&p.local) {
                            s.guards.insert(dst.local, s.guards[&p.local].clone());
                        } else if let Some(rt) = self.resolve_ref_target(body, *p, &s) {
                            s.refs.insert(dst.local, rt);
                        }
                        None
                    }
                    Rvalue::Use(op, _) => {
                        if let Some(p) = operand(op)
                            && p.projection.is_empty()
                        {
                            if s.guards.contains_key(&p.local) {
                                s.guards.insert(dst.local, s.guards[&p.local].clone());
                            }
                            if let Some(rt) = s.refs.get(&p.local).cloned() {
                                s.refs.insert(dst.local, rt);
                            }
                            if let Some(c) = s.checked.get(&p.local).cloned() {
                                s.checked.insert(dst.local, c);
                            } else {
                                s.checked.remove(&dst.local);
                            }
                            if let Some(es) = s.callee_err_spans.get(&p.local).cloned() {
                                s.callee_err_spans.insert(dst.local, es);
                            }
                        }
                        self.expr(body, op, &s)
                    }
                    Rvalue::Discriminant(p) => {
                        if p.projection.is_empty() {
                            if let Some(&dv) = s.known_discriminants.get(&p.local) {
                                s.known_disc_locals.insert(dst.local, dv);
                            }
                            if s.checked.contains_key(&p.local)
                                && let Some(adt) = body.local_decls[p.local].ty.ty_adt_def()
                            {
                                self.disc_adts.insert(
                                    (dk.0, dk.1, dst.local.as_usize()),
                                    (p.local, adt.did()),
                                );
                            }
                        }
                        None
                    }
                    Rvalue::UnaryOp(uop, op) => match uop {
                        UnOp::Not if op.ty(body, self.tcx).is_bool() => {
                            Some(Expr::Not(Box::new(self.expr(body, op, &s)?)))
                        }
                        UnOp::Neg if op.ty(body, self.tcx).is_signed() => Some(Expr::Bin(
                            Binary::Sub,
                            Box::new(Expr::Int(0)),
                            Box::new(self.expr(body, op, &s)?),
                        )),
                        _ => return None,
                    },
                    Rvalue::BinaryOp(op, pair) => {
                        let both_bool = pair.0.ty(body, self.tcx).is_bool()
                            && pair.1.ty(body, self.tcx).is_bool();
                        let a = self.expr(body, &pair.0, &s)?;
                        let b = self.expr(body, &pair.1, &s)?;
                        match op {
                            BinOp::AddWithOverflow => {
                                Some(Expr::Bin(Binary::Add, Box::new(a), Box::new(b)))
                            }
                            BinOp::SubWithOverflow => {
                                Some(Expr::Bin(Binary::Sub, Box::new(a), Box::new(b)))
                            }
                            BinOp::MulWithOverflow => {
                                Some(Expr::Bin(Binary::Mul, Box::new(a), Box::new(b)))
                            }
                            BinOp::Lt => Some(Expr::Bin(Binary::Lt, Box::new(a), Box::new(b))),
                            BinOp::Le => Some(Expr::Bin(Binary::Le, Box::new(a), Box::new(b))),
                            BinOp::Gt => Some(Expr::Bin(Binary::Gt, Box::new(a), Box::new(b))),
                            BinOp::Ge => Some(Expr::Bin(Binary::Ge, Box::new(a), Box::new(b))),
                            BinOp::Eq => Some(Expr::Bin(Binary::Eq, Box::new(a), Box::new(b))),
                            BinOp::Ne => Some(Expr::Not(Box::new(Expr::Bin(
                                Binary::Eq,
                                Box::new(a),
                                Box::new(b),
                            )))),
                            BinOp::BitAnd if both_bool => {
                                Some(Expr::Bin(Binary::And, Box::new(a), Box::new(b)))
                            }
                            BinOp::BitOr if both_bool => {
                                Some(Expr::Bin(Binary::Or, Box::new(a), Box::new(b)))
                            }
                            _ => return None,
                        }
                    }
                    Rvalue::Aggregate(k, agg_fields) => {
                        if let AggregateKind::Adt(d, v, ..) = &**k {
                            let vname = self.tcx.adt_def(*d).variant(*v).name.as_str();
                            match vname {
                                "Some" | "Ok" => {
                                    s.checked.insert(dst.local, Expr::Bool(true));
                                    s.callee_err_spans.remove(&dst.local);
                                    if agg_fields.len() == 1
                                        && let Some(first) = agg_fields.iter().next()
                                    {
                                        self.expr(body, first, &s)
                                    } else {
                                        None
                                    }
                                }
                                "None" | "Err" => {
                                    s.checked.insert(dst.local, Expr::Bool(false));
                                    let err_pos = span(self.tcx, stmt.source_info.span);
                                    s.callee_err_spans.insert(dst.local, err_pos.clone());
                                    if dst.local == RETURN_PLACE {
                                        if frames.is_empty() {
                                            s.err = true;
                                        }
                                        if s.err_span.is_none() {
                                            s.err_span = Some(err_pos);
                                        }
                                    }
                                    skip_value_update = true;
                                    s.values.remove(&dst.local);
                                    None
                                }
                                _ => None,
                            }
                        } else {
                            None
                        }
                    }
                    _ => None,
                };
                if !dst.projection.is_empty() {
                    let key = self.field(body, *dst, &s)?;
                    s.fields.insert(key, val?);
                } else if !skip_value_update {
                    if let Some(v) = val {
                        s.values.insert(dst.local, v);
                    } else {
                        s.values.remove(&dst.local);
                    }
                }
            }

            let term = bb.terminator();
            let pos = span(self.tcx, term.source_info.span);
            let end = match &term.kind {
                TerminatorKind::Goto { target, .. } => {
                    i = *target;
                    continue;
                }
                TerminatorKind::Assert {
                    target,
                    cond,
                    expected,
                    ..
                } => {
                    let p = operand(cond)?;
                    let assert_cond = if !p.projection.is_empty() && !*expected {
                        let result = s.values.get(&p.local)?.clone();
                        let tuple = body.local_decls[p.local].ty;
                        let ty = tuple.tuple_fields().first()?.to_owned();
                        let (min, max) = self.limits(ty)?;
                        let lo = Expr::Bin(
                            Binary::Ge,
                            Box::new(result.clone()),
                            Box::new(Expr::Int(min)),
                        );
                        let hi = Expr::Bin(Binary::Le, Box::new(result), Box::new(Expr::Int(max)));
                        Expr::Bin(Binary::And, Box::new(lo), Box::new(hi))
                    } else if p.projection.is_empty() && body.local_decls[p.local].ty.is_bool() {
                        let c = self.expr(body, cond, &s)?;
                        if *expected {
                            c
                        } else {
                            Expr::Not(Box::new(c))
                        }
                    } else {
                        return None;
                    };
                    let unwind = self.push_exit(ExitKind::UnwindExit, pos, s.fields.clone());
                    ir::Terminator::Branch(
                        assert_cond,
                        self.walk(cur_def, body, *target, s, frames)?,
                        unwind,
                    )
                }
                TerminatorKind::Call {
                    func,
                    args,
                    destination,
                    target,
                    ..
                } => {
                    if frames.is_empty() && self.locks.contains_key(&i) {
                        let next = self.acquire(body, i, &mut s)?;
                        // A poisoned nested lock can leave prior updates visible.
                        let fail = self.push_exit(ExitKind::UnwindExit, pos, s.fields.clone());
                        let key = format!("acquired_{}", i.as_usize());
                        self.section.inputs.insert(key.clone(), ScalarTy::Bool);
                        let normal = self.walk(cur_def, body, next, s, frames)?;
                        self.section.blocks[index as usize].next =
                            ir::Terminator::Branch(Expr::Pre(key), normal, fail);
                        return Some(index);
                    }
                    let (d, _) = func.const_fn_def()?;
                    let path = self.tcx.def_path_str(d);
                    let arg = args.first().and_then(|a| operand(&a.node));
                    if path == "std::mem::drop" && s.guards.contains_key(&arg?.local) {
                        let lock = s.guards[&arg?.local].clone();
                        s.guards.retain(|_, r| *r != lock);
                        if !s.guards.is_empty() {
                            i = (*target)?;
                            continue;
                        }
                        self.section.blocks[index as usize].next = ir::Terminator::Exit(ir::Exit {
                            kind: ExitKind::DropExit,
                            span: Some(pos),
                            post: s.fields,
                        });
                        return Some(index);
                    } else if path.ends_with("::deref_mut") || path.ends_with("::deref") {
                        if !s.guards.contains_key(&arg?.local) {
                            return None;
                        }
                        s.refs.insert(
                            destination.local,
                            RefTarget::Whole(s.guards[&arg?.local].clone()),
                        );
                    } else if [
                        "::checked_add",
                        "::checked_sub",
                        "::checked_mul",
                        "::saturating_add",
                        "::saturating_sub",
                        "::saturating_mul",
                    ]
                    .iter()
                    .any(|suffix| path.ends_with(suffix))
                        && !d.is_local()
                    {
                        let ty = args.first()?.node.ty(body, self.tcx);
                        let (min, max) = self.limits(ty)?;
                        let a = self.expr(body, &args[0].node, &s)?;
                        let b = self.expr(body, &args.get(1)?.node, &s)?;
                        let bin = if path.ends_with("_add") {
                            Binary::Add
                        } else if path.ends_with("_sub") {
                            Binary::Sub
                        } else {
                            Binary::Mul
                        };
                        let result = Expr::Bin(bin, Box::new(a), Box::new(b));
                        let lo = Expr::Bin(
                            Binary::Ge,
                            Box::new(result.clone()),
                            Box::new(Expr::Int(min)),
                        );
                        let hi = Expr::Bin(
                            Binary::Le,
                            Box::new(result.clone()),
                            Box::new(Expr::Int(max)),
                        );
                        if path.contains("::checked_") {
                            s.checked.insert(
                                destination.local,
                                Expr::Bin(Binary::And, Box::new(lo), Box::new(hi)),
                            );
                            s.values.insert(destination.local, result);
                            s.callee_err_spans.insert(destination.local, pos.clone());
                        } else {
                            s.values.insert(
                                destination.local,
                                Expr::If(
                                    Box::new(lo),
                                    Box::new(Expr::If(
                                        Box::new(hi),
                                        Box::new(result),
                                        Box::new(Expr::Int(max)),
                                    )),
                                    Box::new(Expr::Int(min)),
                                ),
                            );
                        }
                    } else if path.ends_with("::ok_or") && !d.is_local() {
                        if let Some(p) = arg {
                            if let Some(c) = s.checked.get(&p.local).cloned() {
                                s.checked.insert(destination.local, c);
                            }
                            if let Some(v) = s.values.get(&p.local).cloned() {
                                s.values.insert(destination.local, v);
                            }
                            if let Some(es) = s.callee_err_spans.get(&p.local).cloned() {
                                s.callee_err_spans.insert(destination.local, es);
                            }
                        }
                    } else if path.ends_with("::branch") {
                        if let Some(p) = arg {
                            if let Some(c) = s.checked.get(&p.local) {
                                s.condition = Some(c.clone());
                                if let Some(val) = s.values.get(&p.local).cloned() {
                                    s.values.insert(destination.local, val);
                                }
                            }
                            if let Some(es) = s.callee_err_spans.get(&p.local).cloned() {
                                s.callee_err_spans.insert(destination.local, es);
                            }
                        }
                        s.question = true;
                    } else if path.ends_with("::from_residual") {
                        if let Some(p) = arg
                            && let Some(es) = s.callee_err_spans.get(&p.local).cloned()
                        {
                            s.err_span.get_or_insert(es);
                        } else {
                            s.err_span.get_or_insert_with(|| pos.clone());
                        }
                        if frames.is_empty() {
                            s.err = true;
                        }
                    } else if d.is_local() {
                        // Bounded pure local-callee inlining.
                        if frames.len() >= MAX_INLINE_DEPTH {
                            return None;
                        }
                        if d == cur_def || frames.iter().any(|f| f.def_id == d) {
                            return None;
                        }
                        let callee_body = self.tcx.optimized_mir(d);
                        if !callee_is_pure_safe(self.tcx, d, callee_body) {
                            return None;
                        }
                        let resume_bb = (*target)?;
                        let mut callee_state = State::default();
                        callee_state.fields = s.fields.clone();

                        for (idx, a) in args.iter().enumerate() {
                            let param_local = Local::from_usize(idx + 1);
                            let param_ty = callee_body.local_decls[param_local].ty;
                            if param_ty.is_unit() {
                                continue;
                            } else if scalar(param_ty).is_some() {
                                let e = self.expr(body, &a.node, &s)?;
                                callee_state.values.insert(param_local, e);
                            } else if param_ty.is_ref() {
                                let p = operand(&a.node)?;
                                let rt = self.resolve_ref_target(body, p, &s)?;
                                callee_state.refs.insert(param_local, rt);
                            } else {
                                return None;
                            }
                        }

                        let mut next_frames = frames.to_vec();
                        next_frames.push(CallerFrame {
                            def_id: cur_def,
                            body,
                            resume_bb,
                            destination: destination.local,
                            caller_state: s,
                        });
                        let inlined =
                            self.walk(d, callee_body, START_BLOCK, callee_state, &next_frames)?;
                        self.section.blocks[index as usize].next = ir::Terminator::Goto(inlined);
                        return Some(index);
                    } else {
                        return None;
                    }
                    i = (*target)?;
                    continue;
                }
                TerminatorKind::Return if !frames.is_empty() => {
                    let frame = frames.last().unwrap();
                    let parent_frames = &frames[..frames.len() - 1];
                    let mut resumed = frame.caller_state.clone();
                    resumed.fields = s.fields;
                    if let Some(v) = s.values.get(&RETURN_PLACE).cloned() {
                        resumed.values.insert(frame.destination, v);
                    } else {
                        resumed.values.remove(&frame.destination);
                    }
                    if let Some(c) = s.checked.get(&RETURN_PLACE).cloned() {
                        resumed.checked.insert(frame.destination, c);
                    } else {
                        resumed.checked.remove(&frame.destination);
                    }
                    if let Some(es) = s.err_span.clone() {
                        resumed.callee_err_spans.insert(frame.destination, es);
                    }
                    let cont = self.walk(
                        frame.def_id,
                        frame.body,
                        frame.resume_bb,
                        resumed,
                        parent_frames,
                    )?;
                    self.section.blocks[index as usize].next = ir::Terminator::Goto(cont);
                    return Some(index);
                }
                TerminatorKind::SwitchInt { discr, targets } => {
                    if s.question {
                        s.question = false;
                        let key = format!("try_ok_{}", i.as_usize());
                        let predicate = s.condition.take().unwrap_or_else(|| {
                            self.section.inputs.insert(key.clone(), ScalarTy::Bool);
                            Expr::Pre(key)
                        });
                        let (a, b) = (targets.target_for_value(0), targets.target_for_value(1));
                        match predicate {
                            Expr::Bool(true) => {
                                i = a;
                                continue;
                            }
                            Expr::Bool(false) => {
                                i = b;
                                continue;
                            }
                            cond => {
                                ir::Terminator::Branch(
                                    cond,
                                    self.walk(cur_def, body, a, s.clone(), frames)?,
                                    self.walk(cur_def, body, b, s, frames)?,
                                )
                            }
                        }
                    } else if let Some(p) = operand(discr)
                        && p.projection.is_empty()
                        && let Some(&dv) = s.known_disc_locals.get(&p.local)
                    {
                        i = targets.target_for_value(dv);
                        continue;
                    } else if let Some(p) = operand(discr)
                        && let Some((src_local, adt_did)) =
                            self.disc_adts.get(&(dk.0, dk.1, p.local.as_usize())).copied()
                        && let Some(cond) = s.checked.get(&src_local).cloned()
                    {
                        let adt = self.tcx.adt_def(adt_did);
                        let mut ok_bb = None;
                        let mut err_bb = None;
                        for (vidx, variant) in adt.variants().iter_enumerated() {
                            let discr_val = adt.discriminant_for_variant(self.tcx, vidx).val;
                            let target = targets.target_for_value(discr_val);
                            match variant.name.as_str() {
                                "Some" | "Ok" | "Continue" => ok_bb = Some(target),
                                "None" | "Err" | "Break" => err_bb = Some(target),
                                _ => {}
                            }
                        }
                        let (a, b) = (ok_bb?, err_bb?);
                        match cond {
                            Expr::Bool(true) => {
                                i = a;
                                continue;
                            }
                            Expr::Bool(false) => {
                                i = b;
                                continue;
                            }
                            c => {
                                ir::Terminator::Branch(
                                    c,
                                    self.walk(cur_def, body, a, s.clone(), frames)?,
                                    self.walk(cur_def, body, b, s, frames)?,
                                )
                            }
                        }
                    } else if discr.ty(body, self.tcx).is_bool() {
                        let cond = self.expr(body, discr, &s)?;
                        let (a, b) = (targets.target_for_value(1), targets.target_for_value(0));
                        match cond {
                            Expr::Bool(true) => {
                                i = a;
                                continue;
                            }
                            Expr::Bool(false) => {
                                i = b;
                                continue;
                            }
                            c => {
                                ir::Terminator::Branch(
                                    c,
                                    self.walk(cur_def, body, a, s.clone(), frames)?,
                                    self.walk(cur_def, body, b, s, frames)?,
                                )
                            }
                        }
                    } else {
                        return None;
                    }
                }
                TerminatorKind::Drop { place, target, .. } => {
                    if s.guards.contains_key(&place.local) {
                        let lock = s.guards[&place.local].clone();
                        s.guards.retain(|_, r| *r != lock);
                        if !s.guards.is_empty() {
                            i = *target;
                            continue;
                        }
                        let exit_span = if s.err {
                            s.err_span.clone().unwrap_or(pos)
                        } else {
                            pos
                        };
                        ir::Terminator::Exit(ir::Exit {
                            kind: if s.err {
                                ExitKind::EarlyReturnErr
                            } else {
                                ExitKind::Normal
                            },
                            span: Some(exit_span),
                            post: s.fields,
                        })
                    } else if place.projection.is_empty()
                        && s.moved_lock_results.contains(&place.local)
                    {
                        i = *target;
                        continue;
                    } else if !place
                        .ty(body, self.tcx)
                        .ty
                        .needs_drop(self.tcx, ty::TypingEnv::non_body_analysis(self.tcx, cur_def))
                    {
                        i = *target;
                        continue;
                    } else {
                        return None;
                    }
                }
                _ => return None,
            };
            self.section.blocks[index as usize].next = end;
            return Some(index);
        }
    }
}

pub fn extract<'tcx>(
    tcx: TyCtxt<'tcx>,
    root_def: DefId,
    body: &'tcx Body<'tcx>,
    start: BasicBlock,
    n: &str,
    r: &str,
    locks: &Map<BasicBlock, String>,
) -> CriticalSectionIr {
    let mut root_param_names = Set::new();
    let mut state = State::default();
    let mut inputs = Map::new();
    for info in &body.var_debug_info {
        if let VarDebugInfoContents::Place(p) = info.value
            && body.args_iter().any(|a| a == p.local)
            && let Some(ty) = scalar(body.local_decls[p.local].ty)
        {
            let key = info.name.to_string();
            root_param_names.insert(key.clone());
            state.values.insert(p.local, Expr::Pre(key.clone()));
            inputs.insert(key, ty);
        }
    }
    let mut b = Builder {
        locks: locks.clone(),
        tcx,
        root_body: body,
        root_param_names,
        disc_adts: Map::new(),
        section: CriticalSectionIr {
            struct_names: vec![],
            function: n.into(),
            locks: vec![r.into()],
            inputs,
            blocks: vec![],
            complete: false,
        },
    };
    let _ = b.root_body;
    if let Some(entry) = b.acquire(body, start, &mut state) {
        b.section.complete = b.walk(root_def, body, entry, state, &[]).is_some();
    }
    if !b.section.complete {
        b.section.blocks.clear();
    }
    b.section
}
