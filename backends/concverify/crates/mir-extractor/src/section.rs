//! Critical-section SMT IR extractor for `mir-extractor v3`.
//!
//! Supports:
//! - Direct, `unwrap`/`expect`/`?`, `if let Ok`, `match Ok/Err`, AND dual-branch
//!   poison-recovery `match m.lock() { Ok(g) => g, Err(p) => p.into_inner() }`.
//! - Benign formatting/logging/hint skipping when no `&mut` guard ref escapes.
//! - Compile-time `const` / promoted scalar reference evaluation and `assert!` /
//!   `assert_eq!` tuple/deref tracking, mapping diverging panic calls to `UnwindExit`.
//! - Bounded local pure helper and local closure (`Fn::call`) inlining.

use super::*;
use crate::const_eval::{self, operand};
use crate::effects;
use crate::primitives::{self, PrimitiveOp};
use rustc_hir::def::DefKind;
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
    /// `PoisonError<Guard>` temporaries tracking the lock being recovered via `into_inner`.
    poison_errors: Map<Local, String>,
    /// `LockResult` / `ControlFlow` temporaries whose guard was moved out on `Ok`/`Continue`/`Err`.
    moved_lock_results: Set<Local>,
    /// Statically known enum discriminant values on the active control-flow edge.
    known_discriminants: Map<Local, u128>,
    known_disc_locals: Map<Local, u128>,
    refs: Map<Local, RefTarget>,
    /// Pure immutable references to scalar values (e.g. `assert_eq!` `&left`, `&right`).
    scalar_refs: Map<Local, Expr>,
    /// Pure 2+-tuple elements carrying scalar expressions (e.g. `(&a, &b)` in `assert_eq!`).
    tuples: Map<Local, Map<usize, Expr>>,
    /// Closure upvar bindings for local closure inlining.
    closure_defs: Map<Local, DefId>,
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
    disc_adts: Map<(u32, u32, usize), (Local, DefId)>,
}

fn scalar(t: rustc_middle::ty::Ty<'_>) -> Option<ScalarTy> {
    use ScalarTy::*;
    Some(match t.peel_refs().to_string().as_str() {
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
        DefKind::Fn | DefKind::AssocFn | DefKind::Closure
    ) {
        return false;
    }
    if matches!(tcx.def_kind(d), DefKind::Fn | DefKind::AssocFn)
        && tcx.fn_sig(d).skip_binder().safety().is_unsafe()
    {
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
    fn seed_guard_struct_fields(&mut self, ty: rustc_middle::ty::Ty<'tcx>) {
        if let ty::Adt(_, args) = ty.kind()
            && let Some(payload) = args.types().next()
            && let ty::Adt(def, payload_args) = payload.kind()
        {
            let key = self.tcx.item_name(def.did()).to_string();
            if !self.section.struct_names.contains(&key) {
                self.section.struct_names.push(key);
            }
            if def.is_struct() {
                for field in &def.non_enum_variant().fields {
                    let fname = field.name.to_string();
                    if !self.root_param_names.contains(&fname)
                        && let Some(st) = scalar(field.ty(self.tcx, *payload_args).skip_normalization())
                    {
                        self.section.inputs.entry(fname).or_insert(st);
                    }
                }
            }
        }
    }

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
            if p.projection.is_empty()
                || (p.projection.len() == 1 && matches!(p.projection[0], ProjectionElem::Deref))
            {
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

    fn expr(&mut self, cur_def: DefId, body: &Body<'tcx>, op: &Operand<'tcx>, s: &State) -> Option<Expr> {
        if let Some(e) = const_eval::eval_operand_expr(self.tcx, cur_def, body, op) {
            return Some(e);
        }
        let p = operand(op)?;
        if p.projection.len() == 1
            && matches!(p.projection[0], ProjectionElem::Deref)
            && let Some(e) = s.scalar_refs.get(&p.local)
        {
            return Some(e.clone());
        }
        if p.projection.len() == 1
            && let ProjectionElem::Field(fi, _) = p.projection[0]
            && let Some(tmap) = s.tuples.get(&p.local)
            && let Some(e) = tmap.get(&fi.as_usize())
        {
            return Some(e.clone());
        }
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

    /// Acquire a lock at `i`, returning either a single continuation block or
    /// `(ok_bb, err_bb, poison_local)` when `match m.lock()` recovers poison in `Err`.
    fn acquire_arms(
        &mut self,
        body: &Body<'tcx>,
        i: BasicBlock,
        state: &mut State,
    ) -> Option<(BasicBlock, Option<(BasicBlock, Local)>)> {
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

        let call_dest_ty = body.local_decls[call_dest.local].ty.to_string();
        if primitives::classify_guard_type(&call_dest_ty).is_some() {
            self.seed_guard_struct_fields(body.local_decls[call_dest.local].ty);
            state.guards.insert(call_dest.local, lock);
            return Some((next, None));
        }

        let mut entry = next;
        if let TerminatorKind::Call {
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
                || crate::effects::is_poison_recover_call(
                    self.tcx,
                    &path,
                    args,
                    body,
                    destination.local,
                )
            {
                self.seed_guard_struct_fields(body.local_decls[destination.local].ty);
                state.guards.insert(destination.local, lock);
                return Some((after, None));
            } else if path.ends_with("::branch") {
                state.moved_lock_results.insert(call_dest.local);
                state.moved_lock_results.insert(destination.local);
                entry = after;
            } else {
                return None;
            }
        }

        let TerminatorKind::SwitchInt { ref targets, .. } =
            body.basic_blocks[entry].terminator().kind
        else {
            return None;
        };
        state.moved_lock_results.insert(call_dest.local);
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

        let mut ok_found = None;
        let mut err_poison = None;
        for (disc_val, arm_bb) in targets.iter() {
            if body.basic_blocks[arm_bb].is_cleanup {
                continue;
            }
            for stmt in &body.basic_blocks[arm_bb].statements {
                if let StatementKind::Assign(pair) = &stmt.kind {
                    let dst_ty = body.local_decls[pair.0.local].ty.to_string();
                    if ok_found.is_none() && primitives::classify_guard_type(&dst_ty).is_some() {
                        ok_found = Some((Some(disc_val), arm_bb, pair.0.local));
                    } else if err_poison.is_none()
                        && dst_ty.contains("PoisonError")
                        && pair.0.projection.is_empty()
                    {
                        err_poison = Some((arm_bb, pair.0.local));
                    }
                }
            }
        }
        if ok_found.is_none() {
            let arm_bb = targets.otherwise();
            if !body.basic_blocks[arm_bb].is_cleanup {
                for stmt in &body.basic_blocks[arm_bb].statements {
                    if let StatementKind::Assign(pair) = &stmt.kind {
                        let dst_ty = body.local_decls[pair.0.local].ty.to_string();
                        if primitives::classify_guard_type(&dst_ty).is_some() {
                            ok_found = Some((None, arm_bb, pair.0.local));
                            break;
                        }
                    }
                }
            }
        }
        let (disc_val, ok_bb, g_local) = ok_found?;
        if let Some(dv) = disc_val {
            state.known_discriminants.insert(disc_src, dv);
            state.known_discriminants.insert(call_dest.local, dv);
        }
        self.seed_guard_struct_fields(body.local_decls[g_local].ty);
        state.guards.insert(g_local, lock.clone());

        // Enable dual-branch poison checking only when the `Err` arm actually extracts a `PoisonError`.
        let poison_branch = err_poison.filter(|(ebb, _)| {
            // Confirm `Err` arm invokes `PoisonError::into_inner` before merging back.
            let mut cur = *ebb;
            for _ in 0..4 {
                if let TerminatorKind::Call { func, .. } = &body.basic_blocks[cur].terminator().kind
                    && let Some((c, _)) = func.const_fn_def()
                    && matches!(
                        primitives::classify_path(&self.tcx.def_path_str(c)),
                        Some(PrimitiveOp::PoisonIntoInner)
                    )
                {
                    return true;
                }
                if let TerminatorKind::Goto { target, .. } = body.basic_blocks[cur].terminator().kind {
                    cur = target;
                } else {
                    break;
                }
            }
            false
        });
        if let Some((_, p_local)) = poison_branch {
            state.poison_errors.insert(p_local, lock);
        }
        Some((ok_bb, poison_branch))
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

    fn has_mut_guard_or_field_arg(
        &self,
        body: &Body<'tcx>,
        args: &[rustc_span::Spanned<Operand<'tcx>>],
        s: &State,
    ) -> bool {
        args.iter().any(|a| {
            let aty = a.node.ty(body, self.tcx);
            if matches!(aty.kind(), ty::Ref(_, _, rustc_ast::Mutability::Mut))
                && let Some(p) = operand(&a.node)
            {
                s.guards.contains_key(&p.local) || s.refs.contains_key(&p.local)
            } else {
                false
            }
        })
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
                        } else if let Some(key) = self.field(body, *p, &s) {
                            let e = s.fields.get(&key).cloned().unwrap_or(Expr::Pre(key));
                            s.scalar_refs.insert(dst.local, e);
                        } else if let Some(e) = s.values.get(&p.local).cloned() {
                            s.scalar_refs.insert(dst.local, e);
                        } else if let Some(sr) = s.scalar_refs.get(&p.local).cloned()
                            && p.projection.len() == 1
                            && matches!(p.projection[0], ProjectionElem::Deref)
                        {
                            s.scalar_refs.insert(dst.local, sr);
                        }
                        None
                    }
                    Rvalue::Use(op, _) => {
                        if let Some(p) = operand(op)
                            && p.projection.is_empty()
                        {
                            if let Some(lk) = s.guards.get(&p.local).cloned() {
                                s.guards.insert(dst.local, lk);
                            }
                            if let Some(lk) = s.poison_errors.get(&p.local).cloned() {
                                s.poison_errors.insert(dst.local, lk);
                            }
                            if let Some(rt) = s.refs.get(&p.local).cloned() {
                                s.refs.insert(dst.local, rt);
                            }
                            if let Some(sr) = s.scalar_refs.get(&p.local).cloned() {
                                s.scalar_refs.insert(dst.local, sr);
                            }
                            if let Some(tm) = s.tuples.get(&p.local).cloned() {
                                s.tuples.insert(dst.local, tm);
                            }
                            if let Some(cd) = s.closure_defs.get(&p.local).copied() {
                                s.closure_defs.insert(dst.local, cd);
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
                        if let Some(p) = operand(op)
                            && p.projection.len() == 1
                            && let ProjectionElem::Field(fi, _) = p.projection[0]
                            && let Some(e) = s.tuples.get(&p.local).and_then(|m| m.get(&fi.as_usize())).cloned()
                        {
                            s.scalar_refs.insert(dst.local, e.clone());
                            Some(e)
                        } else {
                            self.expr(cur_def, body, op, &s)
                        }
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
                            Some(Expr::Not(Box::new(self.expr(cur_def, body, op, &s)?)))
                        }
                        UnOp::Neg if op.ty(body, self.tcx).is_signed() => Some(Expr::Bin(
                            Binary::Sub,
                            Box::new(Expr::Int(0)),
                            Box::new(self.expr(cur_def, body, op, &s)?),
                        )),
                        _ => return None,
                    },
                    Rvalue::BinaryOp(op, pair) => {
                        let both_bool = pair.0.ty(body, self.tcx).is_bool()
                            && pair.1.ty(body, self.tcx).is_bool();
                        let a = self.expr(cur_def, body, &pair.0, &s)?;
                        let b = self.expr(cur_def, body, &pair.1, &s)?;
                        match op {
                            BinOp::AddWithOverflow | BinOp::Add => {
                                Some(Expr::Bin(Binary::Add, Box::new(a), Box::new(b)))
                            }
                            BinOp::SubWithOverflow | BinOp::Sub => {
                                Some(Expr::Bin(Binary::Sub, Box::new(a), Box::new(b)))
                            }
                            BinOp::MulWithOverflow | BinOp::Mul => {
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
                    Rvalue::Aggregate(k, agg_fields) => match &**k {
                        AggregateKind::Closure(cid, _) => {
                            s.closure_defs.insert(dst.local, *cid);
                            None
                        }
                        AggregateKind::Tuple => {
                            let mut tmap = Map::new();
                            for (idx, fv) in agg_fields.iter().enumerate() {
                                if let Some(e) = self.expr(cur_def, body, fv, &s).or_else(|| {
                                    operand(fv).and_then(|p| s.scalar_refs.get(&p.local).cloned())
                                }) {
                                    tmap.insert(idx, e);
                                }
                            }
                            if !tmap.is_empty() {
                                s.tuples.insert(dst.local, tmap);
                            }
                            None
                        }
                        AggregateKind::Adt(d, v, ..) => {
                            let vname = self.tcx.adt_def(*d).variant(*v).name.as_str();
                            match vname {
                                "Some" | "Ok" => {
                                    s.checked.insert(dst.local, Expr::Bool(true));
                                    s.callee_err_spans.remove(&dst.local);
                                    if agg_fields.len() == 1
                                        && let Some(first) = agg_fields.iter().next()
                                    {
                                        self.expr(cur_def, body, first, &s)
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
                        }
                        _ => None,
                    },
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
                        let c = self.expr(cur_def, body, cond, &s)?;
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
                    // Diverging panic call (e.g. `assert_failed`, `panic`, `begin_panic`) -> UnwindExit!
                    if target.is_none() {
                        ir::Terminator::Exit(ir::Exit {
                            kind: ExitKind::UnwindExit,
                            span: Some(pos),
                            post: s.fields,
                        })
                    } else if frames.is_empty() && self.locks.contains_key(&i) {
                        let (ok_bb, poison_arm) = self.acquire_arms(body, i, &mut s)?;
                        let fail = self.push_exit(ExitKind::UnwindExit, pos, s.fields.clone());
                        let key = format!("acquired_{}", i.as_usize());
                        self.section.inputs.insert(key.clone(), ScalarTy::Bool);
                        let normal = if let Some((err_bb, _)) = poison_arm {
                            let pkey = format!("poison_ok_{}", i.as_usize());
                            self.section.inputs.insert(pkey.clone(), ScalarTy::Bool);
                            let ok_id = self.walk(cur_def, body, ok_bb, s.clone(), frames)?;
                            let err_id = self.walk(cur_def, body, err_bb, s, frames)?;
                            let merge_id = self.section.blocks.len() as u32;
                            self.section.blocks.push(ir::Block {
                                bindings: vec![],
                                next: ir::Terminator::Branch(Expr::Pre(pkey), ok_id, err_id),
                            });
                            merge_id
                        } else {
                            self.walk(cur_def, body, ok_bb, s, frames)?
                        };
                        self.section.blocks[index as usize].next =
                            ir::Terminator::Branch(Expr::Pre(key), normal, fail);
                        return Some(index);
                    } else {
                        let (d, _) = func.const_fn_def()?;
                        let path = self.tcx.def_path_str(d);
                        let prim = primitives::classify_path(&path);
                        let arg = args.first().and_then(|a| operand(&a.node));

                        if matches!(prim, Some(PrimitiveOp::Drop))
                            && s.guards.contains_key(&arg?.local)
                        {
                            let lock = s.guards[&arg?.local].clone();
                            s.guards.retain(|_, r| *r != lock);
                            if !s.guards.is_empty() {
                                i = (*target)?;
                                continue;
                            }
                            self.section.blocks[index as usize].next =
                                ir::Terminator::Exit(ir::Exit {
                                    kind: ExitKind::DropExit,
                                    span: Some(pos),
                                    post: s.fields,
                                });
                            return Some(index);
                        } else if matches!(prim, Some(PrimitiveOp::PoisonIntoInner))
                            && let Some(p) = arg
                            && let Some(lock) = s.poison_errors.get(&p.local).cloned()
                        {
                            self.seed_guard_struct_fields(body.local_decls[destination.local].ty);
                            s.guards.insert(destination.local, lock);
                        } else if matches!(prim, Some(PrimitiveOp::Deref)) {
                            if !s.guards.contains_key(&arg?.local) {
                                return None;
                            }
                            s.refs.insert(
                                destination.local,
                                RefTarget::Whole(s.guards[&arg?.local].clone()),
                            );
                        } else if matches!(prim, Some(PrimitiveOp::CheckedArith)) && !d.is_local() {
                            let ty = args.first()?.node.ty(body, self.tcx);
                            let (min, max) = self.limits(ty)?;
                            let a = self.expr(cur_def, body, &args[0].node, &s)?;
                            let b = self.expr(cur_def, body, &args.get(1)?.node, &s)?;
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
                        } else if matches!(prim, Some(PrimitiveOp::TryBranch)) {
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
                        } else if matches!(prim, Some(PrimitiveOp::TryFromResidual)) {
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
                        } else if matches!(prim, Some(PrimitiveOp::ClosureCall(_))) {
                            if frames.len() >= MAX_INLINE_DEPTH {
                                return None;
                            }
                            let op0 = &args.first()?.node;
                            let cid = match op0.ty(body, self.tcx).peel_refs().kind() {
                                ty::Closure(id, _) | ty::FnDef(id, _) => *id,
                                _ => s.closure_defs.get(&operand(op0)?.local).copied()?,
                            };
                            if !cid.is_local() || cid == cur_def || frames.iter().any(|f| f.def_id == cid) {
                                return None;
                            }
                            let callee_body = self.tcx.optimized_mir(cid);
                            if !callee_is_pure_safe(self.tcx, cid, callee_body) {
                                return None;
                            }
                            let resume_bb = (*target)?;
                            let mut callee_state = State::default();
                            callee_state.fields = s.fields.clone();
                            let param_base = if matches!(tcx_kind(self.tcx, cid), DefKind::Closure) {
                                2usize
                            } else {
                                1usize
                            };
                            if let Some(p1) = args.get(1).and_then(|a| operand(&a.node))
                                && let Some(tmap) = s.tuples.get(&p1.local)
                            {
                                for (idx, e) in tmap {
                                    callee_state
                                        .values
                                        .insert(Local::from_usize(param_base + idx), e.clone());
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
                                self.walk(cid, callee_body, START_BLOCK, callee_state, &next_frames)?;
                            self.section.blocks[index as usize].next = ir::Terminator::Goto(inlined);
                            return Some(index);
                        } else if d.is_local() {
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
                                    let e = self.expr(cur_def, body, &a.node, &s)?;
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
                        } else if !self.has_mut_guard_or_field_arg(body, args, &s)
                            && effects::is_section_benign_call(
                                self.tcx,
                                d,
                                &path,
                                body,
                                args,
                                *destination,
                            )
                        {
                            // Pure formatting/logging/hint call with no mutable guard/field borrow.
                        } else {
                            return None;
                        }
                        i = (*target)?;
                        continue;
                    }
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
                            cond => ir::Terminator::Branch(
                                cond,
                                self.walk(cur_def, body, a, s.clone(), frames)?,
                                self.walk(cur_def, body, b, s, frames)?,
                            ),
                        }
                    } else if let Some(p) = operand(discr)
                        && p.projection.is_empty()
                        && let Some(&dv) = s.known_disc_locals.get(&p.local)
                    {
                        i = targets.target_for_value(dv);
                        continue;
                    } else if let Some(p) = operand(discr)
                        && let Some((src_local, adt_did)) = self
                            .disc_adts
                            .get(&(dk.0, dk.1, p.local.as_usize()))
                            .copied()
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
                            c => ir::Terminator::Branch(
                                c,
                                self.walk(cur_def, body, a, s.clone(), frames)?,
                                self.walk(cur_def, body, b, s, frames)?,
                            ),
                        }
                    } else if discr.ty(body, self.tcx).is_bool() {
                        let cond = self.expr(cur_def, body, discr, &s).unwrap_or_else(|| {
                            let key = format!("cond_bb{}", i.as_usize());
                            self.section.inputs.insert(key.clone(), ScalarTy::Bool);
                            Expr::Pre(key)
                        });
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
                            c => ir::Terminator::Branch(
                                c,
                                self.walk(cur_def, body, a, s.clone(), frames)?,
                                self.walk(cur_def, body, b, s, frames)?,
                            ),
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
                    } else if !place.ty(body, self.tcx).ty.needs_drop(
                        self.tcx,
                        ty::TypingEnv::non_body_analysis(self.tcx, cur_def),
                    ) {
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

fn tcx_kind<'tcx>(tcx: TyCtxt<'tcx>, d: DefId) -> DefKind {
    tcx.def_kind(d)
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
    if let Some((ok_bb, poison_arm)) = b.acquire_arms(body, start, &mut state) {
        b.section.complete = if let Some((err_bb, _)) = poison_arm {
            let pkey = format!("poison_ok_{}", start.as_usize());
            b.section.inputs.insert(pkey.clone(), ScalarTy::Bool);
            match (
                b.walk(root_def, body, ok_bb, state.clone(), &[]),
                b.walk(root_def, body, err_bb, state, &[]),
            ) {
                (Some(ok_id), Some(err_id)) => {
                    let root = b.section.blocks.len() as u32;
                    // Move root branch to index 0 so domain-smt starts at block 0.
                    b.section.blocks.insert(
                        0,
                        ir::Block {
                            bindings: vec![],
                            next: ir::Terminator::Branch(Expr::Pre(pkey), ok_id + 1, err_id + 1),
                        },
                    );
                    for blk in b.section.blocks.iter_mut().skip(1) {
                        match &mut blk.next {
                            ir::Terminator::Goto(t) => *t += 1,
                            ir::Terminator::Branch(_, a, c) => {
                                *a += 1;
                                *c += 1;
                            }
                            ir::Terminator::Exit(_) => {}
                        }
                    }
                    let _ = root;
                    true
                }
                _ => false,
            }
        } else {
            b.walk(root_def, body, ok_bb, state, &[]).is_some()
        };
    }
    if !b.section.complete {
        b.section.blocks.clear();
    }
    b.section
}
