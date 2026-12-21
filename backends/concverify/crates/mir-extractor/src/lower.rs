use super::*;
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
fn role(s: &str) -> String {
    if let Some(worker) = s.strip_prefix("main::cf_")
        && worker != "main"
        && !worker.contains("::")
    {
        return name(worker);
    }
    name(s)
}
fn name(s: &str) -> String {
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

fn is_scalar_ty(ty: rustc_middle::ty::Ty<'_>) -> bool {
    ty.is_bool() || ty.is_integral()
}

fn const_expr<'tcx>(tcx: TyCtxt<'tcx>, body: &Body<'tcx>, op: &Operand<'tcx>) -> Option<Expr> {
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

fn collect_body_inits<'tcx>(
    tcx: TyCtxt<'tcx>,
    body: &Body<'tcx>,
) -> (Map<Local, Expr>, Map<Local, (String, Map<String, Expr>, bool)>) {
    let mut assign_count = Map::<Local, usize>::new();
    let mut mutated = Set::<Local>::new();
    for arg in body.args_iter() {
        mutated.insert(arg);
    }
    for bb in body.basic_blocks.iter() {
        for stmt in &bb.statements {
            if let StatementKind::Assign(pair) = &stmt.kind {
                let (dst, rv) = &**pair;
                *assign_count.entry(dst.local).or_default() += 1;
                if !dst.projection.is_empty() {
                    mutated.insert(dst.local);
                }
                match rv {
                    Rvalue::Ref(_, rustc_middle::mir::BorrowKind::Mut { .. }, p)
                    | Rvalue::RawPtr(rustc_middle::mir::RawPtrKind::Mut, p) => {
                        mutated.insert(p.local);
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
                            for (f, v) in adt
                                .non_enum_variant()
                                .fields
                                .iter()
                                .zip(fields.iter())
                            {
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
            debug_names.insert(p.local, name(info.name.as_str()));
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
                        if dst.projection.is_empty()
                            && operand(op) == Some(Place::from(cur)) =>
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
                                    return format!("lock_{}", name(f.name.as_str()));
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
                && tcx.def_path_str(callee).contains("::Arc::")
                && tcx.def_path_str(callee).ends_with("::new")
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

pub fn extract(tcx: TyCtxt<'_>, map: Option<&Value>) -> SyncIR {
    let mut sections = vec![];
    let mut initializations = vec![];
    let mut facts = MirFacts::default();
    let mut locations = Map::new();
    let mut resources = Set::new();
    let mut kinds = Map::<String, &str>::new();
    let mut functions: Vec<Value> = vec![];
    let mut calls = Map::<String, Vec<(String, SourceSpan)>>::new();
    let mut sync_sites = vec![];
    let mut unsafe_sites = vec![];
    let mut constructors = 0;
    let mut atomics = Map::<String, bool>::new();
    let mut atomic_initial = Vec::new();
    let mut bool_initial = Vec::new();
    let mut numeric_initial = Vec::new();
    let mut numeric_locks = Set::new();
    let mut field_initial = Map::<String, Vec<i64>>::new();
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
    let mut channels = Vec::new();
    let mut channel_used = false;
    facts.soundness_boundary = SoundnessBoundary {
        unsafe_free: true,
        color_complete: true,
        alias_complete: true,
        ..Default::default()
    };
    for id in tcx.mir_keys(()) {
        let d = id.to_def_id();
        if !matches!(
            tcx.def_kind(d),
            rustc_hir::def::DefKind::Fn
                | rustc_hir::def::DefKind::AssocFn
                | rustc_hir::def::DefKind::Closure
        ) {
            continue;
        }
        let body = tcx.optimized_mir(d);
        if matches!(tcx.def_kind(d), rustc_hir::def::DefKind::AssocFn)
            && tcx.is_automatically_derived(tcx.parent(d))
            && !body.local_decls.iter().any(|decl| {
                let t = decl.ty.to_string();
                [
                    "Mutex", "RwLock", "Condvar", "Atomic", "mpsc", "Barrier", "Once",
                    "Sender", "Receiver", "JoinHandle", "Semaphore", "*mut ", "*const ",
                ]
                .iter()
                .any(|k| t.contains(k))
            })
        {
            continue;
        }
        let n = role(&tcx.def_path_str(d));
        if let Some(layout) = body
            .coroutine
            .as_ref()
            .and_then(|c| c.coroutine_layout.as_ref())
        {
            for (variant, fields) in layout.variant_fields.iter_enumerated().skip(3) {
                for saved in fields {
                    let ty = layout.field_tys[*saved].ty.to_string();
                    if ty.contains("MutexGuard<")
                        || ty.contains("RwLockReadGuard<")
                        || ty.contains("RwLockWriteGuard<")
                    {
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
        if let Some(hir) = tcx.hir_maybe_body_owned_by(*id) {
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
        let mut changes = Map::new();
        let mut sites = vec![];
        let mut held = Map::<String, SourceSpan>::new();
        let mut dependencies = Map::<Local, Set<String>>::new();
        let mut decisions = Set::<String>::new();
        let mut reads = Map::<String, (String, SourceSpan)>::new();
        let mut released = Map::<String, SourceSpan>::new();
        let mut handles = Map::new();
        let mut orderings = Map::new();
        let mut locals = Vec::new();
        let mut bool_reads = Map::<Local, String>::new();
        let mut int_reads = Map::<Local, String>::new();
        let mut lock_ids = Map::new();
        let mut conditional = Map::new();
        // LockResult patterns move the guard only on the Ok/Continue edge.
        // The compiler subsequently tests the same discriminant for drop glue.
        for bb in body.basic_blocks.iter().filter(|b| !b.is_cleanup) {
            for stmt in &bb.statements {
                if let StatementKind::Assign(pair) = &stmt.kind
                    && let Rvalue::Use(op, _) = &pair.1
                    && let Some(src) = operand(op)
                    && src
                        .projection
                        .iter()
                        .any(|p| matches!(p, ProjectionElem::Downcast(..)))
                    && body.local_decls[pair.0.local]
                        .ty
                        .to_string()
                        .starts_with("std::sync::MutexGuard<")
                {
                    conditional.insert(src.local, pair.0.local);
                }
            }
        }
        let mut deferred = Set::new();
        for info in &body.var_debug_info {
            if let VarDebugInfoContents::Place(p) = info.value
                && p.projection.is_empty()
            {
                let ty = body.local_decls[p.local].ty.peel_refs().to_string();
                if [
                    "std::sync::Mutex<",
                    "std::sync::RwLock<",
                    "std::sync::Condvar",
                ]
                .iter()
                .any(|k| ty.starts_with(k))
                {
                    aliases.insert(p.local, name(info.name.as_str()));
                }
            }
        }
        for arg in body.args_iter() {
            let ty = body.local_decls[arg].ty.peel_refs().to_string();
            if ty.starts_with("std::sync::Mutex<") || ty.starts_with("std::sync::RwLock<") {
                aliases
                    .entry(arg)
                    .or_insert_with(|| format!("arg{}", arg.as_usize()));
            }
        }
        for decl in body.local_decls.iter() {
            let t = decl.ty.to_string();
            if (t.contains("dyn ") && !t.contains("Any +"))
                || (t.contains("Vec<") && t.contains("Mutex<"))
            {
                facts.soundness_boundary.alias_complete = false;
            }
            if body.coroutine.is_none() && (t.contains("*mut ") || t.contains("*const ")) {
                facts.soundness_boundary.unsafe_free = false;
                effects.has_unsafe = true;
            }
        }
        for (bid, bb) in body
            .basic_blocks
            .iter_enumerated()
            .filter(|(_, b)| !b.is_cleanup)
        {
            let line = std::cell::Cell::new(0usize);
            let mut emit = |mut op: Value, pos: &SourceSpan| {
                let sid = if line.get() == 0 {
                    format!("{bid:?}")
                } else {
                    format!("{bid:?}_{}", line.get())
                };
                line.set(line.get() + 1);
                locations.insert(format!("main::{n}::{sid}"), pos.clone());
                op["sid"] = sid.into();
                ops.push(op);
            };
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
                    aliases.insert(dst.local, format!("static_{}", name(&tcx.def_path_str(id))));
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
                    if let Some(h) = handles.get(&p.local).copied() {
                        handles.insert(dst.local, h);
                    }
                    if conditional.get(&p.local) == Some(&dst.local)
                        && let Some(r) = aliases.get(&p.local)
                    {
                        emit(json!({"kind":"mutex_lock","resource":r}), &pos);
                    }
                    let field = p.projection.iter().find_map(|e| {
                        if let ProjectionElem::Field(i, ty) = e
                            && (ty.to_string().contains("Mutex<")
                                || ty.to_string().contains("RwLock<")
                                || ty.to_string().contains("atomic::Atomic")
                                || ty.to_string().ends_with("Condvar"))
                        {
                            Some(
                                field_name(body, p)
                                    .map(|key| format!("lock_{}", name(&key)))
                                    .unwrap_or_else(|| format!("lock{}", i.as_u32())),
                            )
                        } else {
                            None
                        }
                    });
                    if let Some(r) = field.or_else(|| aliases.get(&p.local).cloned()) {
                        aliases.insert(dst.local, r.clone());
                        if !p.projection.is_empty()
                            && held.contains_key(&r)
                            && !conditional.contains_key(&p.local)
                            && matches!(rv, Rvalue::Use(..))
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
                                emit(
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
                            emit(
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
            match &t.kind {
                TerminatorKind::Call {
                    func,
                    args,
                    destination,
                    ..
                } => {
                    let Some((callee, _)) = func.const_fn_def() else {
                        facts.soundness_boundary.alias_complete = false;
                        emit(json!({"kind":"return"}), &pos);
                        continue;
                    };
                    let path = tcx.def_path_str(callee);
                    let arg = args.first().and_then(|a| operand(&a.node)).map(|p| p.local);
                    let binding = arg.and_then(|a| aliases.get(&a)).cloned();
                    if path.contains("::atomic::Atomic") || path.contains("::atomic::<impl Atomic")
                    {
                        let method = path.rsplit("::").next().unwrap();
                        if method == "new" {
                            if let Some(v) = args.first().and_then(|a| constant(&a.node)) {
                                atomic_initial.push(v);
                            } else {
                                unsupported(&mut facts, "dynamic_atomic_initializer", &pos);
                            }
                        } else {
                            sync_sites.push((n.clone(), path.clone(), pos.clone()));
                            effects.sync_effects.insert(path.clone());
                            let r = binding.unwrap_or_else(|| "atomic_value".into());
                            let boolean = args[0].node.ty(body, tcx).to_string().contains("bool");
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
                                if method != "store" {
                                    locals.push(json!({"name":dst,"type":if boolean{"Bool"}else{"Int"},"modeled":true,"init":if boolean{json!(false)}else{json!(0)}}));
                                }
                                emit(op, &pos)
                            };
                            match method {
                                "load" if ord(1).is_some() => emit_atomic(
                                    json!({"kind":"atomic_load","resource":r,"dst":dst,"ordering":ord(1)}),
                                ),
                                "store" if ord(2).is_some() && val(1).is_some() => emit_atomic(
                                    json!({"kind":"atomic_store","resource":r,"value":val(1),"ordering":ord(2)}),
                                ),
                                "fetch_add" if ord(2).is_some() && val(1).is_some() => emit_atomic(
                                    json!({"kind":"atomic_cas","resource":r,"expected":r,"desired":format!("{r} + {}",val(1).unwrap()),"dst":dst,"ordering":ord(2)}),
                                ),
                                "compare_exchange"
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
                                _ => unsupported(&mut facts, &path, &pos),
                            }
                        }
                    } else if path.contains("::mpsc::")
                        && (path.ends_with("::sync_channel") || path.ends_with("::channel"))
                    {
                        channels.push(args.first().and_then(|a| constant(&a.node)));
                        if channels.last() == Some(&None) {
                            unsupported(&mut facts, "unbounded_or_dynamic_channel", &pos);
                        }
                    } else if path.contains("::mpsc::")
                        && (path.ends_with("::send") || path.ends_with("::recv"))
                    {
                        channel_used = true;
                        effects.sync_effects.insert(path.clone());
                        sync_sites.push((n.clone(), path.clone(), pos.clone()));
                        if path.ends_with("::send") {
                            if let Some(value) = args.get(1).and_then(|a| constant(&a.node)) {
                                emit(
                                    json!({"kind":"channel_send","channel":"mailbox","value":value.to_string()}),
                                    &pos,
                                );
                            } else {
                                unsupported(&mut facts, "nonconstant_channel_payload", &pos);
                            }
                        } else {
                            emit(
                                json!({"kind":"channel_recv","channel":"mailbox","dst":"_"}),
                                &pos,
                            );
                        }
                    } else if callee.is_local() {
                        let target = role(&path);
                        calls
                            .entry(n.clone())
                            .or_default()
                            .push((target.clone(), pos.clone()));
                        emit(json!({"kind":"call","func":target}), &pos);
                    } else if path == "std::thread::spawn" {
                        sync_sites.push((n.clone(), path.clone(), pos.clone()));
                        effects.sync_effects.insert(path.clone());
                        let ty = args[0].node.ty(body, tcx);
                        let def = match ty.kind() {
                            ty::Closure(id, _) | ty::FnDef(id, _) => *id,
                            _ => {
                                facts.soundness_boundary.color_complete = false;
                                continue;
                            }
                        };
                        let target = name(&tcx.def_path_str(def));
                        handles.insert(destination.local, destination.local);
                        emit(
                            json!({"kind":"spawn","func":target,"handle":format!("h{}",destination.local.as_usize())}),
                            &pos,
                        );
                    } else if path.ends_with("::join") && path.contains("JoinHandle") {
                        if let Some(h) = arg.and_then(|a| handles.get(&a)) {
                            emit(
                                json!({"kind":"join","handle":format!("h{}",h.as_usize())}),
                                &pos,
                            )
                        } else {
                            facts.soundness_boundary.color_complete = false;
                        }
                    } else if path.contains("::Condvar::")
                        && (path.ends_with("::notify_one")
                            || path.ends_with("::notify_all")
                            || path.ends_with("::wait"))
                    {
                        let cond = binding.unwrap_or_else(|| "condition".into());
                        resources.insert(cond.clone());
                        kinds.insert(cond.clone(), "Condvar");
                        sync_sites.push((n.clone(), path.clone(), pos.clone()));
                        effects.sync_effects.insert(path.clone());
                        if path.ends_with("::wait") {
                            if let Some(lock) = args
                                .get(1)
                                .and_then(|a| operand(&a.node))
                                .and_then(|p| aliases.get(&p.local))
                                .cloned()
                            {
                                aliases.insert(destination.local, lock.clone());
                                emit(
                                    json!({"kind":"condvar_wait","condvar":cond,"lock":lock}),
                                    &pos,
                                );
                            } else {
                                facts.soundness_boundary.alias_complete = false;
                            }
                        } else {
                            emit(
                                json!({"kind":if path.ends_with("::notify_one"){"condvar_notify"}else{"condvar_notify_all"},"condvar":cond}),
                                &pos,
                            );
                        }
                    } else if (path.contains("::Mutex::") && path.ends_with("::lock"))
                        || (path.contains("::RwLock::")
                            && (path.ends_with("::read") || path.ends_with("::write")))
                    {
                        let rw = path.contains("::RwLock::");
                        let r = binding
                            .unwrap_or_else(|| if rw { "rwlock".into() } else { "mutex".into() });
                        kinds.insert(r.clone(), if rw { "RwLock" } else { "Mutex" });
                        if held.contains_key(&r) {
                            unsupported(&mut facts, "nested_same_guard", &pos);
                        }
                        lock_ids.insert(bid, r.clone());
                        resources.insert(r.clone());
                        changes.insert(bid, (r.clone(), true));
                        held.insert(r.clone(), pos.clone());
                        aliases.insert(destination.local, r.clone());
                        sync_sites.push((n.clone(), path.clone(), pos.clone()));
                        effects.sync_effects.insert(path.clone());
                        let by_try=t.successors().next().is_some_and(|i|matches!(body.basic_blocks[i].terminator().kind,TerminatorKind::Call{destination,..} if conditional.contains_key(&destination.local)));
                        if !rw && (conditional.contains_key(&destination.local) || by_try) {
                            deferred.insert(destination.local);
                        } else {
                            emit(
                                json!({"kind":if !rw{"mutex_lock"}else if path.ends_with("::read"){"rwlock_read"}else{"rwlock_write"},"resource":r}),
                                &pos,
                            );
                        }
                    } else if path.ends_with("::branch") || path.ends_with("::from_residual") {
                        if conditional.contains_key(&destination.local)
                            && let Some(r) = binding
                        {
                            aliases.insert(destination.local, r);
                        }
                    } else if [
                        "::checked_add",
                        "::checked_sub",
                        "::saturating_add",
                        "::saturating_sub",
                    ]
                    .iter()
                    .any(|k| path.ends_with(k))
                    {
                        // Arithmetic is tracked separately in the guarded section.
                    } else if path.ends_with("::drop") {
                        drop = binding;
                    } else if path.ends_with("::unwrap")
                        || path.ends_with("::expect")
                        || path.ends_with("::deref")
                        || path.ends_with("::deref_mut")
                        || path.ends_with("::clone")
                    {
                        if path.ends_with("::unwrap") || path.ends_with("::expect") {
                            effects.may_panic = true;
                        }
                        if let Some(r) = binding {
                            aliases.insert(destination.local, r);
                        }
                    } else if path.ends_with("::new")
                        && (path.contains("::Mutex::")
                            || path.contains("::RwLock::")
                            || path.contains("::Condvar::"))
                    {
                        if path.contains("::Mutex::") || path.contains("::RwLock::") {
                            let is_rw = path.contains("::RwLock::");
                            let lock = resolve_init_lock(
                                tcx,
                                body,
                                destination.local,
                                &aliases,
                                is_rw,
                            );
                            if let Some(arg_op) = args.first().map(|a| &a.node) {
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
                                        function: n.clone(),
                                        lock,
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
                                        function: n.clone(),
                                        lock,
                                        values,
                                        complete,
                                        span: Some(pos.clone()),
                                    });
                                } else {
                                    initializations.push(InitState {
                                        struct_names: vec![],
                                        function: n.clone(),
                                        lock,
                                        values: Map::new(),
                                        complete: false,
                                        span: Some(pos.clone()),
                                    });
                                }
                            }
                        }
                        if body.local_decls[destination.local]
                            .ty
                            .to_string()
                            .contains("Mutex<bool>")
                        {
                            if let Some(v) = args.first().and_then(|a| constant(&a.node)) {
                                bool_initial.push(v);
                            }
                        } else if path.contains("::Mutex::")
                            && let Some(v) = args.first().and_then(|a| constant(&a.node))
                        {
                            numeric_initial.push(v);
                        }
                        constructors += 1;
                    } else if !(path.contains("::Arc::") && path.ends_with("::new")) {
                        if path.contains("::sync::") || path.contains("::thread::") {
                            effects.sync_effects.insert(path.clone());
                            sync_sites.push((n.clone(), path.clone(), pos.clone()));
                        }
                        unsupported(&mut facts, &path, &pos);
                    }
                }
                TerminatorKind::Drop { place, .. } => {
                    if !conditional.contains_key(&place.local) && !deferred.contains(&place.local) {
                        drop = aliases.get(&place.local).cloned();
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
                TerminatorKind::Return
                | TerminatorKind::Unreachable
                | TerminatorKind::Goto { .. } => {}
                _ => unsupported(&mut facts, "unmodeled_terminator", &pos),
            }
            if let Some(r) = drop {
                changes.insert(bid, (r.clone(), false));
                held.remove(&r);
                released.insert(r.clone(), pos.clone());
                emit(
                    json!({"kind":if kinds.get(&r)==Some(&"RwLock"){"rwlock_unlock"}else{"mutex_unlock"},"resource":r}),
                    &pos,
                );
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
                    emit(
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
                        emit(
                            json!({"kind":"branch","nondeterministic":true,"cond":"0 == 0","then":target(*successor),"else":next}),
                            &pos,
                        );
                    }
                }
            } else if let Some(j) = successors.first() {
                emit(json!({"kind":"goto","target":format!("{j:?}")}), &pos)
            } else {
                emit(json!({"kind":"return"}), &pos)
            }
        }
        // Definite locksets meet by intersection. Revisit successors when a
        // backedge or a second predecessor removes a previously assumed guard.
        let mut ins = Map::from([(START_BLOCK, Set::<String>::new())]);
        let mut pending = vec![START_BLOCK];
        while let Some(b) = pending.pop() {
            let mut state = ins[&b].clone();
            if let Some((r, acquire)) = changes.get(&b) {
                if *acquire {
                    state.insert(r.clone());
                } else {
                    state.remove(r);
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
                if ins.get(&succ) != Some(&meet) {
                    ins.insert(succ, meet);
                    pending.push(succ);
                }
            }
        }
        for (bid, index) in sites {
            facts.o3_data_guards[index].definitely_held_locks =
                ins.get(&bid).cloned().unwrap_or_default();
        }
        if !held.is_empty() {
            unsupported(&mut facts, "unresolved_guard_drop", &span(tcx, body.span));
        }
        for (start, r) in &lock_ids {
            if ins.get(start).is_some_and(Set::is_empty) {
                sections.push(crate::section::extract(tcx, body, *start, &n, r, &lock_ids));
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
    if resources.contains("mutex") && constructors > 1 {
        facts.soundness_boundary.alias_complete = false;
    }

    if let Some(map) = map {
        // A function hole is allowed to implement its declared protocol. An
        // unfilled Anchor stub must never discharge that protocol vacuously.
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
                // Match the actual lowered operation and resource, including the field
                // binding emitted by Anchor. Ordering is checked by refinement.
                if protocol && let Some(steps) = declared {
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

                for (caller, edges) in &calls {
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
        .map(|r| json!({"name":r,"kind":"sync","type":kinds[r],"mode":"Sync"}))
        .collect();
    if channel_used {
        if let [Some(capacity)] = channels.as_slice() {
            resources.insert("mailbox".into());
            defs.push(json!({"name":"mailbox","kind":"sync","type":"Channel","mode":"Sync","base":"Int","capacity":capacity}));
            // std mpsc disconnection unblocks waiting endpoints. Do not certify
            // protocol properties until endpoint lifetimes have been established.
            unsupported(
                &mut facts,
                "channel_disconnect_semantics",
                &sync_sites
                    .iter()
                    .find(|(_, path, _)| path.contains("::mpsc::"))
                    .unwrap()
                    .2,
            );
        } else {
            facts.soundness_boundary.alias_complete = false;
        }
    }
    for (key, boolean) in &atomics {
        if atomic_initial.len() > 1 {
            facts.soundness_boundary.alias_complete = false;
        }
        let init = atomic_initial.first().copied().unwrap_or(0);
        resources.insert(key.clone());
        defs.push(json!({"name":key,"kind":"var","type":"Atomic","base":if *boolean{"Bool"}else{"Int"},"init":if *boolean{json!(init!=0)}else{json!(init)}}));
    }
    let mut protection = vec![];
    for (boolean, locks, initial) in [
        (true, &bool_locks, &bool_initial),
        (false, &numeric_locks, &numeric_initial),
    ] {
        for (r, field) in locks {
            let values = if let Some(f) = field {
                field_initial.get(f)
            } else {
                Some(initial)
            };
            let v = match values.map(Vec::as_slice) {
                Some([v]) => *v,
                _ => {
                    facts.soundness_boundary.alias_complete = false;
                    0
                }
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
        let Some(role) = f["name"].as_str().filter(|k| k.contains("closure_")) else {
            continue;
        };
        let ops = f["body"].as_array().unwrap();
        if ops
            .iter()
            .all(|op| matches!(op["kind"].as_str(), Some("goto" | "return" | "call")))
            && let Some([(callee, _)]) = calls.get(role).map(Vec::as_slice)
        {
            forwarding.insert(role.to_string(), callee.clone());
        }
    }
    for f in &mut functions {
        for op in f["body"].as_array_mut().unwrap() {
            if op["kind"] == "spawn"
                && let Some(role) = op["func"].as_str().and_then(|key| forwarding.get(key))
            {
                op["func"] = json!(role);
            }
        }
    }
    let program=serde_json::from_value(json!({"program":"mir","version":"3.5.0","entry":"main::main","modules":[{"name":"main","provides":{"resources":resources,"functions":facts.effects.keys().collect::<Vec<_>>()},"resources":defs,"protection":protection,"functions":functions}]})).unwrap();
    SyncIR {
        schema: Schema::V1,
        program,
        facts,
        locations,
        sections,
        initializations,
    }
}
