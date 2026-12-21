use super::*;
use crate::lower::operand;
use std::collections::{BTreeMap as Map, BTreeSet as Set};
use sync_ir::sync::{self as ir, Binary, CriticalSectionIr, ExitKind, Expr, ScalarTy};

#[derive(Clone, Default)]
struct State {
    guards: Map<Local, String>,
    refs: Map<Local, String>,
    values: Map<Local, Expr>,
    fields: Map<String, Expr>,
    visited: Set<BasicBlock>,
    err: bool,
    question: bool,
    checked: Map<Local, Expr>,
    condition: Option<Expr>,
}
struct Builder<'a, 'tcx> {
    tcx: TyCtxt<'tcx>,
    body: &'a Body<'tcx>,
    locks: Map<BasicBlock, String>,
    section: CriticalSectionIr,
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
// Summarize a side-effect-free boolean validator by evaluating both
// possible inputs. Reject calls, indirect accesses, loops and other results.
fn validator<'tcx>(tcx: TyCtxt<'tcx>, body: &Body<'tcx>, value: bool) -> Option<bool> {
    if body.arg_count != 1 || !body.local_decls[Local::from_usize(1)].ty.is_bool() {
        return None;
    }
    let mut locals = Map::from([(Local::from_usize(1), value)]);
    let mut result = None;
    let mut i = START_BLOCK;
    for _ in 0..body.basic_blocks.len() {
        let block = &body.basic_blocks[i];
        for stmt in &block.statements {
            let StatementKind::Assign(pair) = &stmt.kind else {
                continue;
            };
            let (dst, rv) = &**pair;
            if !dst.projection.is_empty() {
                return None;
            }
            if dst.local == RETURN_PLACE {
                let Rvalue::Aggregate(k, _) = rv else {
                    return None;
                };
                let AggregateKind::Adt(d, v, ..) = &**k else {
                    return None;
                };
                result = match tcx.adt_def(*d).variant(*v).name.as_str() {
                    "Ok" => Some(true),
                    "Err" => Some(false),
                    _ => return None,
                };
            } else if body.local_decls[dst.local].ty.is_bool() {
                let Rvalue::Use(op, _) = rv else { return None };
                let b = *locals.get(&operand(op)?.local)?;
                locals.insert(dst.local, b);
            } else if !body.local_decls[dst.local].ty.is_unit() {
                return None;
            }
        }
        i = match &block.terminator().kind {
            TerminatorKind::SwitchInt { discr, targets } => {
                targets.target_for_value(*locals.get(&operand(discr)?.local)? as u128)
            }
            TerminatorKind::Goto { target, .. } => *target,
            TerminatorKind::Return => return result,
            _ => return None,
        };
    }
    None
}

impl<'a, 'tcx> Builder<'a, 'tcx> {
    fn field(&mut self, p: Place<'tcx>, s: &State) -> Option<String> {
        if !s.refs.contains_key(&p.local) || p.projection.is_empty() {
            return None;
        }
        let base = self.body.local_decls[p.local].ty.peel_refs();
        let (key, ty) = match p.projection.last()? {
            ProjectionElem::Field(i, t) => {
                let adt = base.ty_adt_def()?;
                if !adt.is_struct()
                    || p.projection.len() != 2
                    || i.as_usize() >= adt.non_enum_variant().fields.len()
                {
                    return None;
                }
                (adt.non_enum_variant().fields[*i].name.to_string(), *t)
            }
            ProjectionElem::Deref => {
                let lock = &s.refs[&p.local];
                (
                    if lock == "mutex" || lock == "rwlock" {
                        "value".into()
                    } else {
                        lock.clone()
                    },
                    base,
                )
            }
            _ => return None,
        };
        if !matches!(p.projection.last(),Some(ProjectionElem::Deref)) && self.body.var_debug_info.iter().any(|info|info.name.as_str()==key && matches!(info.value,VarDebugInfoContents::Place(local) if self.body.args_iter().any(|a|a==local.local))){return None}
        self.section.inputs.insert(key.clone(), scalar(ty)?);
        Some(key)
    }
    fn expr(&mut self, op: &Operand<'tcx>, s: &State) -> Option<Expr> {
        if let Operand::Constant(c) = op {
            let v = c.const_.try_to_scalar_int()?;
            let ty = op.ty(self.body, self.tcx);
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
        if let Some(key) = self.field(p, s) {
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
    fn acquire(&mut self, i: BasicBlock, state: &mut State) -> Option<BasicBlock> {
        let lock = self.locks.get(&i)?.clone();
        if !self.section.locks.contains(&lock) {
            self.section.locks.push(lock.clone())
        }
        let TerminatorKind::Call {
            target: Some(next), ..
        } = self.body.basic_blocks[i].terminator().kind
        else {
            return None;
        };
        let mut entry = next;
        let mut guard = None;
        if let TerminatorKind::Call {
            ref func,
            destination,
            target: Some(after),
            ..
        } = self.body.basic_blocks[next].terminator().kind
        {
            let path = self.tcx.def_path_str(func.const_fn_def()?.0);
            if path.ends_with("::expect") || path.ends_with("::unwrap") {
                guard = Some(destination.local)
            } else if !path.ends_with("::branch") {
                return None;
            }
            entry = after;
        }
        if guard.is_none() {
            let TerminatorKind::SwitchInt { ref targets, .. } =
                self.body.basic_blocks[entry].terminator().kind
            else {
                return None;
            };
            entry = targets.target_for_value(0);
            for stmt in &self.body.basic_blocks[entry].statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && self.body.local_decls[pair.0.local]
                        .ty
                        .to_string()
                        .contains("Guard<")
                {
                    guard = Some(pair.0.local);
                    break;
                }
            }
        }
        let local = guard?;
        let ty = self.body.local_decls[local].ty;
        if let rustc_middle::ty::Adt(_, args) = ty.kind()
            && let Some(payload) = args.types().next()
            && let Some(def) = payload.ty_adt_def()
        {
            let key = self.tcx.item_name(def.did()).to_string();
            if !self.section.struct_names.contains(&key) {
                self.section.struct_names.push(key)
            }
        }
        state.guards.insert(local, lock);
        Some(entry)
    }
    fn walk(&mut self, mut i: BasicBlock, mut s: State) -> Option<u32> {
        let index = self.section.blocks.len() as u32;
        if index >= 256 {
            return None;
        }
        self.section.blocks.push(ir::Block {
            bindings: vec![],
            next: ir::Terminator::Goto(index),
        });
        loop {
            if !s.visited.insert(i) {
                return None;
            }
            let bb = &self.body.basic_blocks[i];
            for stmt in &bb.statements {
                let StatementKind::Assign(pair) = &stmt.kind else {
                    continue;
                };
                let (dst, rv) = &**pair;
                let val = match rv {
                    Rvalue::Ref(_, _, p) => {
                        if s.guards.contains_key(&p.local) {
                            s.guards.insert(dst.local, s.guards[&p.local].clone());
                        }
                        None
                    }
                    Rvalue::Use(op, _) => {
                        if let Some(p) = operand(op)
                            && p.projection.is_empty()
                            && s.guards.contains_key(&p.local)
                        {
                            s.guards.insert(dst.local, s.guards[&p.local].clone());
                        }
                        self.expr(op, &s)
                    }
                    Rvalue::BinaryOp(op, pair) => {
                        let op = match op {
                            BinOp::AddWithOverflow => Binary::Add,
                            BinOp::SubWithOverflow => Binary::Sub,
                            BinOp::MulWithOverflow => Binary::Mul,
                            BinOp::Lt => Binary::Lt,
                            BinOp::Le => Binary::Le,
                            BinOp::Gt => Binary::Gt,
                            BinOp::Ge => Binary::Ge,
                            BinOp::Eq => Binary::Eq,
                            _ => return None,
                        };
                        Some(Expr::Bin(
                            op,
                            Box::new(self.expr(&pair.0, &s)?),
                            Box::new(self.expr(&pair.1, &s)?),
                        ))
                    }
                    Rvalue::Aggregate(k, _) => {
                        if let AggregateKind::Adt(d, v, ..) = &**k
                            && self.tcx.adt_def(*d).variant(*v).name.as_str() == "Err"
                        {
                            s.err = true;
                        }
                        None
                    }
                    _ => None,
                };
                if !dst.projection.is_empty() {
                    let key = self.field(*dst, &s)?;
                    s.fields.insert(key, val?);
                } else if let Some(v) = val {
                    s.values.insert(dst.local, v);
                } else {
                    s.values.remove(&dst.local);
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
                    expected: false,
                    ..
                } => {
                    let p = operand(cond)?;
                    let result = s.values.get(&p.local)?.clone();
                    let tuple = self.body.local_decls[p.local].ty;
                    let ty = tuple.tuple_fields().first()?.to_owned();
                    let (min, max) = self.limits(ty)?;
                    let lo = Expr::Bin(
                        Binary::Ge,
                        Box::new(result.clone()),
                        Box::new(Expr::Int(min)),
                    );
                    let hi = Expr::Bin(Binary::Le, Box::new(result), Box::new(Expr::Int(max)));
                    let unwind = self.section.blocks.len() as u32;
                    self.section.blocks.push(ir::Block {
                        bindings: vec![],
                        next: ir::Terminator::Exit(ir::Exit {
                            kind: ExitKind::UnwindExit,
                            span: Some(pos),
                            post: s.fields.clone(),
                        }),
                    });
                    ir::Terminator::Branch(
                        Expr::Bin(Binary::And, Box::new(lo), Box::new(hi)),
                        self.walk(*target, s)?,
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
                    if self.locks.contains_key(&i) {
                        let next = self.acquire(i, &mut s)?;
                        // A poisoned nested lock can leave prior updates visible.
                        let fail = self.section.blocks.len() as u32;
                        self.section.blocks.push(ir::Block {
                            bindings: vec![],
                            next: ir::Terminator::Exit(ir::Exit {
                                kind: ExitKind::UnwindExit,
                                span: Some(pos),
                                post: s.fields.clone(),
                            }),
                        });
                        let key = format!("acquired_{}", i.as_usize());
                        self.section.inputs.insert(key.clone(), ScalarTy::Bool);
                        let normal = self.walk(next, s)?;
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
                    } else if d.is_local()
                        && args.len() == 1
                        && matches!(self.tcx.def_kind(d), rustc_hir::def::DefKind::Fn)
                    {
                        let callee = self.tcx.optimized_mir(d);
                        let yes = validator(self.tcx, callee, true)?;
                        let no = validator(self.tcx, callee, false)?;
                        let condition = self.expr(&args[0].node, &s)?;
                        s.checked.insert(
                            destination.local,
                            Expr::If(
                                Box::new(condition),
                                Box::new(Expr::Bool(yes)),
                                Box::new(Expr::Bool(no)),
                            ),
                        );
                    } else if path.ends_with("::deref_mut") || path.ends_with("::deref") {
                        if !s.guards.contains_key(&arg?.local) {
                            return None;
                        }
                        s.refs
                            .insert(destination.local, s.guards[&arg?.local].clone());
                    } else if [
                        "::checked_add",
                        "::checked_sub",
                        "::saturating_add",
                        "::saturating_sub",
                    ]
                    .iter()
                    .any(|suffix| path.ends_with(suffix))
                        && !d.is_local()
                    {
                        let ty = args.first()?.node.ty(self.body, self.tcx);
                        let (min, max) = self.limits(ty)?;
                        let a = self.expr(&args[0].node, &s)?;
                        let b = self.expr(&args.get(1)?.node, &s)?;
                        let result = Expr::Bin(
                            if path.ends_with("_add") {
                                Binary::Add
                            } else {
                                Binary::Sub
                            },
                            Box::new(a),
                            Box::new(b),
                        );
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
                    } else if path.ends_with("::branch") {
                        if let Some(p) = arg
                            && let Some(c) = s.checked.get(&p.local)
                        {
                            s.condition = Some(c.clone());
                            if let Some(val) = s.values.get(&p.local).cloned() {
                                s.values.insert(destination.local, val);
                            }
                        }
                        s.question = true;
                    } else if path.ends_with("::from_residual") {
                        s.err = true;
                    } else {
                        return None;
                    }
                    i = (*target)?;
                    continue;
                }
                TerminatorKind::SwitchInt { discr, targets } => {
                    if !s.question && !discr.ty(self.body, self.tcx).is_bool() {
                        return None;
                    }
                    let (cond, a, b) = if s.question {
                        s.question = false;
                        let key = format!("try_ok_{}", i.as_usize());
                        let predicate = s.condition.take().unwrap_or_else(|| {
                            self.section.inputs.insert(key.clone(), ScalarTy::Bool);
                            Expr::Pre(key)
                        });
                        (
                            predicate,
                            targets.target_for_value(0),
                            targets.target_for_value(1),
                        )
                    } else {
                        (
                            self.expr(discr, &s)?,
                            targets.target_for_value(1),
                            targets.target_for_value(0),
                        )
                    };
                    ir::Terminator::Branch(cond, self.walk(a, s.clone())?, self.walk(b, s)?)
                }
                TerminatorKind::Drop { place, target, .. }
                    if s.guards.contains_key(&place.local) =>
                {
                    let lock = s.guards[&place.local].clone();
                    s.guards.retain(|_, r| *r != lock);
                    if !s.guards.is_empty() {
                        i = *target;
                        continue;
                    }
                    ir::Terminator::Exit(ir::Exit {
                        kind: if s.err {
                            ExitKind::EarlyReturnErr
                        } else {
                            ExitKind::Normal
                        },
                        span: Some(pos),
                        post: s.fields,
                    })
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
    body: &Body<'tcx>,
    start: BasicBlock,
    n: &str,
    r: &str,
    locks: &Map<BasicBlock, String>,
) -> CriticalSectionIr {
    let mut b = Builder {
        locks: locks.clone(),
        tcx,
        body,
        section: CriticalSectionIr {
            struct_names: vec![],
            function: n.into(),
            locks: vec![r.into()],
            inputs: Map::new(),
            blocks: vec![],
            complete: false,
        },
    };
    let mut state = State::default();
    for info in &body.var_debug_info {
        if let VarDebugInfoContents::Place(p) = info.value
            && body.args_iter().any(|a| a == p.local)
            && let Some(ty) = scalar(body.local_decls[p.local].ty)
        {
            let key = info.name.to_string();
            state.values.insert(p.local, Expr::Pre(key.clone()));
            b.section.inputs.insert(key, ty);
        }
    }
    if let Some(entry) = b.acquire(start, &mut state) {
        b.section.complete = b.walk(entry, state).is_some();
    }
    if !b.section.complete {
        b.section.blocks.clear();
    }
    b.section
}
