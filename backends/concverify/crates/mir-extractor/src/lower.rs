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
fn name(s: &str) -> String {
    s.chars()
        .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
        .collect()
}
struct Safety(bool);
impl<'v> rustc_hir::intravisit::Visitor<'v> for Safety {
    fn visit_block(&mut self, b: &'v rustc_hir::Block<'v>) {
        self.0 |= matches!(
            b.rules,
            rustc_hir::BlockCheckMode::UnsafeBlock(rustc_hir::UnsafeSource::UserProvided)
        );
        rustc_hir::intravisit::walk_block(self, b);
    }
}
fn field_name<'tcx>(body: &Body<'tcx>, p: Place<'tcx>) -> Option<String> {
    let base = body.local_decls[p.local].ty.peel_refs().ty_adt_def()?;
    if !base.is_struct() {
        return None;
    }
    let ProjectionElem::Field(i, _) = p.projection.last()? else {
        return None;
    };
    let field = base.non_enum_variant().fields.get(*i)?;
    Some(field.name.to_string())
}

fn constant(op: &Operand<'_>) -> Option<i64> {
    let Operand::Constant(c) = op else {
        return None;
    };
    let value = c.const_.try_to_scalar_int()?;
    value.to_bits(value.size()).try_into().ok()
}
pub fn extract(tcx: TyCtxt<'_>, map: Option<&Value>) -> SyncIR {
    let mut sections = vec![];
    let mut facts = MirFacts::default();
    let mut locations = Map::new();
    let mut resources = Set::new();
    let mut kinds = Map::<String, &str>::new();
    let mut functions = vec![];
    let mut calls = Map::<String, Vec<(String, SourceSpan)>>::new();
    let mut sync_sites = vec![];
    let mut constructors = 0;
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
        let n = name(&tcx.def_path_str(d));
        let body = tcx.optimized_mir(d);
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
            let mut safety = Safety(false);
            safety.visit_body(hir);
            if safety.0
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
        let mut changes = Map::new();
        let mut sites = vec![];
        let mut held = Map::<String, SourceSpan>::new();
        let mut dependencies = Map::<Local, Set<String>>::new();
        let mut decisions = Set::<String>::new();
        let mut reads = Map::<String, (String, SourceSpan)>::new();
        let mut released = Map::<String, SourceSpan>::new();
        let mut handles = Map::new();
        let mut emit = |mut op: Value, pos: &SourceSpan| {
            let sid = format!("s{}", ops.len());
            locations.insert(format!("main::{n}::{sid}"), pos.clone());
            op["sid"] = sid.into();
            ops.push(op);
        };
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
            for s in &bb.statements {
                let StatementKind::Assign(pair) = &s.kind else {
                    continue;
                };
                let (dst, rv) = &**pair;
                let pos = span(tcx, s.source_info.span);
                let src = match rv {
                    Rvalue::Ref(_, _, p) => Some(*p),
                    Rvalue::Use(op, _) => operand(op),
                    _ => None,
                };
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
                    let field = p.projection.iter().find_map(|e| {
                        if let ProjectionElem::Field(i, ty) = e
                            && (ty.to_string().contains("Mutex<")
                                || ty.to_string().contains("RwLock<")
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
                            && matches!(rv, Rvalue::Use(..))
                        {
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
                        continue;
                    };
                    let path = tcx.def_path_str(callee);
                    let arg = args.first().and_then(|a| operand(&a.node)).map(|p| p.local);
                    let binding = arg.and_then(|a| aliases.get(&a)).cloned();
                    if path.contains("::mpsc::")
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
                        let target = name(&path);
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
                        sections.push(crate::section::extract(tcx, body, bid, &n, &r));
                        resources.insert(r.clone());
                        changes.insert(bid, (r.clone(), true));
                        held.insert(r.clone(), pos.clone());
                        aliases.insert(destination.local, r.clone());
                        sync_sites.push((n.clone(), path.clone(), pos.clone()));
                        effects.sync_effects.insert(path.clone());
                        emit(
                            json!({"kind":if !rw{"mutex_lock"}else if path.ends_with("::read"){"rwlock_read"}else{"rwlock_write"},"resource":r}),
                            &pos,
                        );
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
                    drop = aliases.get(&place.local).cloned();
                }
                TerminatorKind::SwitchInt { discr, .. } => {
                    if let Some(p) = operand(discr)
                        && let Some(from) = dependencies.get(&p.local)
                    {
                        decisions.extend(from.iter().cloned());
                    }
                    unsupported(&mut facts, "branch_requires_cfg", &pos)
                }
                TerminatorKind::Assert { .. } => {
                    effects.may_panic = true;
                    unsupported(&mut facts, "assertion", &pos);
                }
                TerminatorKind::Return => {}
                TerminatorKind::Goto { target, .. } => {
                    if target.as_usize() != bid.as_usize() + 1 {
                        unsupported(&mut facts, "nonlinear_goto", &pos);
                    }
                }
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
        emit(json!({"kind":"return"}), &span(tcx, body.span));
        functions.push(json!({"name":n,"kind":"normal","body":ops}));
        facts.effects.insert(n, effects);
    }
    if (resources.contains("mutex") && constructors > 1)
        || (!resources.is_empty() && constructors > resources.len())
    {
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
            if observed == 0 {
                unsupported(
                    &mut facts,
                    &format!("unresolved_anchor_protocol:{}", hole["id"]),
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

        for key in ["hole_ranges", "fn_hole_ranges"] {
            for (id, range) in map[key].as_object().into_iter().flatten() {
                let inside = |p: &SourceSpan| {
                    let file = range["file"].as_str().unwrap_or("").replace('\\', "/");
                    p.file.replace('\\', "/").ends_with(&file)
                        && (range["start_line"].as_u64().unwrap_or(1)
                            ..=range["end_line"].as_u64().unwrap_or(0))
                            .contains(&(p.line as u64))
                };
                let mut queue = std::collections::VecDeque::new();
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
                        && (e.has_unsafe || !e.sync_effects.is_empty())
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
    let program=serde_json::from_value(json!({"program":"mir","version":"3.5.0","entry":"main::main","modules":[{"name":"main","provides":{"resources":resources,"functions":facts.effects.keys().collect::<Vec<_>>()},"resources":defs,"protection":[],"functions":functions}]})).unwrap();
    SyncIR {
        schema: Schema::V1,
        program,
        facts,
        locations,
        sections,
    }
}
