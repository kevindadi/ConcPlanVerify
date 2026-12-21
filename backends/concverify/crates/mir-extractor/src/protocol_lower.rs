//! Strongly-typed `sync_ir::ast::Program` builder replacing fragile `json!({})` assembly.

use std::collections::{BTreeMap as Map, BTreeSet as Set};
use sync_ir::ast::{
    BaseType, Function, LocalDecl, Module, NameSet, Op, Program, Protection, RequireSet, Resource,
    Stmt,
};
use sync_ir::sync::SourceSpan;

#[derive(Debug, Clone)]
pub struct PendingStmt {
    pub sid: String,
    pub op: Op,
    pub span: Option<SourceSpan>,
}

/// Strongly-typed per-function statement accumulator with provisional-label resolution.
#[derive(Debug, Clone)]
pub struct FnBuilder {
    pub name: String,
    pub kind: String,
    pub locals: Vec<LocalDecl>,
    pub stmts: Vec<PendingStmt>,
}

impl FnBuilder {
    pub fn new(name: impl Into<String>, kind: impl Into<String>) -> Self {
        Self {
            name: name.into(),
            kind: kind.into(),
            locals: Vec::new(),
            stmts: Vec::new(),
        }
    }

    pub fn add_local(
        &mut self,
        name: impl Into<String>,
        ty: BaseType,
        modeled: bool,
        init: Option<serde_json::Value>,
    ) {
        self.locals.push(LocalDecl {
            name: name.into(),
            local_type: ty,
            modeled,
            init,
        });
    }

    pub fn add_bool_local(&mut self, name: impl Into<String>, init: bool) {
        self.add_local(
            name,
            BaseType::Primitive("Bool".into()),
            true,
            Some(serde_json::Value::Bool(init)),
        );
    }

    pub fn add_int_local(&mut self, name: impl Into<String>, init: i64) {
        self.add_local(
            name,
            BaseType::Primitive("Int".into()),
            true,
            Some(serde_json::Value::from(init)),
        );
    }

    pub fn emit(&mut self, sid: impl Into<String>, op: Op, span: Option<SourceSpan>) {
        self.stmts.push(PendingStmt {
            sid: sid.into(),
            op,
            span,
        });
    }

    pub fn emit_at(
        &mut self,
        cur_lbl: &str,
        line: &mut usize,
        op: Op,
        pos: &SourceSpan,
        custom: Option<String>,
    ) {
        let sid = custom.unwrap_or_else(|| {
            let s = if *line == 0 {
                cur_lbl.to_string()
            } else {
                format!("{cur_lbl}_{}", *line)
            };
            *line += 1;
            s
        });
        self.emit(sid, op, Some(pos.clone()));
    }

    /// Normalize provisional statement IDs to `s0..sN`, rewrite control-flow
    /// targets, and populate `locations` with `main::<fn>::<sid>`.
    pub fn finish(self, locations: &mut Map<String, SourceSpan>) -> Function {
        let mut id_map = Map::<String, String>::new();
        for (i, st) in self.stmts.iter().enumerate() {
            id_map.insert(st.sid.clone(), format!("s{i}"));
        }
        let mut body = Vec::with_capacity(self.stmts.len());
        for (i, mut st) in self.stmts.into_iter().enumerate() {
            let new_sid = format!("s{i}");
            if let Some(pos) = st.span {
                locations.insert(format!("main::{}::{new_sid}", self.name), pos);
            }
            match &mut st.op {
                Op::Goto { target } => {
                    if let Some(mapped) = id_map.get(target.as_str()) {
                        *target = mapped.clone();
                    }
                }
                Op::Branch {
                    then, else_target, ..
                } => {
                    if let Some(mapped) = id_map.get(then.as_str()) {
                        *then = mapped.clone();
                    }
                    if let Some(mapped) = id_map.get(else_target.as_str()) {
                        *else_target = mapped.clone();
                    }
                }
                Op::Switch { cases, default, .. } => {
                    for target in cases.values_mut() {
                        if let Some(mapped) = id_map.get(target.as_str()) {
                            *target = mapped.clone();
                        }
                    }
                    if let Some(mapped) = id_map.get(default.as_str()) {
                        *default = mapped.clone();
                    }
                }
                _ => {}
            }
            body.push(Stmt {
                sid: new_sid,
                req: Vec::new(),
                milestone: None,
                op: st.op,
            });
        }

        Function {
            name: self.name,
            kind: self.kind,
            form: "function".into(),
            params: Vec::new(),
            returns: None,
            locals: self.locals,
            body,
            structured_body: Vec::new(),
            effects: None,
            may_block: None,
            locks: Default::default(),
            bound: None,
            req: Vec::new(),
        }
    }
}

pub fn res_sync(name: impl Into<String>, res_type: impl Into<String>) -> Resource {
    Resource {
        name: name.into(),
        kind: "sync".into(),
        res_type: res_type.into(),
        mode: Some("Sync".into()),
        count: None,
        base: None,
        init: None,
        capacity: None,
        req: Vec::new(),
    }
}

pub fn res_counted_sync(
    name: impl Into<String>,
    res_type: impl Into<String>,
    count: i64,
) -> Resource {
    Resource {
        count: Some(count),
        ..res_sync(name, res_type)
    }
}

pub fn res_channel(name: impl Into<String>, capacity: i64) -> Resource {
    Resource {
        name: name.into(),
        kind: "sync".into(),
        res_type: "Channel".into(),
        mode: Some("Sync".into()),
        count: None,
        base: Some(BaseType::Primitive("Int".into())),
        init: None,
        capacity: Some(capacity),
        req: Vec::new(),
    }
}

pub fn res_atomic(name: impl Into<String>, is_bool: bool, init: i64) -> Resource {
    Resource {
        name: name.into(),
        kind: "var".into(),
        res_type: "Atomic".into(),
        mode: None,
        count: None,
        base: Some(BaseType::Primitive(if is_bool { "Bool" } else { "Int" }.into())),
        init: Some(if is_bool {
            serde_json::Value::Bool(init != 0)
        } else {
            serde_json::Value::from(init)
        }),
        capacity: None,
        req: Vec::new(),
    }
}

pub fn res_shared_var(name: impl Into<String>, is_bool: bool, init: i64) -> Resource {
    Resource {
        name: name.into(),
        kind: "var".into(),
        res_type: "Var".into(),
        mode: None,
        count: None,
        base: Some(BaseType::Primitive(if is_bool { "Bool" } else { "Int" }.into())),
        init: Some(if is_bool {
            serde_json::Value::Bool(init != 0)
        } else {
            serde_json::Value::from(init)
        }),
        capacity: None,
        req: Vec::new(),
    }
}

/// Erase single-callee forwarding closures on `Op::Spawn` while keeping their
/// bodies and call graph entries for source diagnostics.
pub fn erase_forwarding_closures(
    functions: &mut [Function],
    calls: &Map<String, Vec<(String, SourceSpan)>>,
) {
    let mut forwarding = Map::<String, String>::new();
    for f in functions.iter() {
        if !f.name.contains("closure_") {
            continue;
        }
        let only_forwarding = f
            .body
            .iter()
            .all(|st| matches!(st.op, Op::Goto { .. } | Op::Return { .. } | Op::Func { .. }));
        if only_forwarding
            && let Some([(callee, _)]) = calls.get(&f.name).map(Vec::as_slice)
        {
            forwarding.insert(f.name.clone(), callee.clone());
        }
    }
    for f in functions.iter_mut() {
        for st in &mut f.body {
            if let Op::Spawn { func, .. } = &mut st.op
                && let Some(target) = forwarding.get(func.as_str())
            {
                *func = target.clone();
            }
        }
    }
}

/// Emit synthesized `main` and concurrent client functions for `--entry` or
/// `--lib-service` / `src/lib.rs` entry plans.
pub fn emit_synth_entry(
    entry_mode: &crate::api_entry::EntryMode,
    functions: &mut Vec<Function>,
    locations: &mut Map<String, SourceSpan>,
    effects_map: &mut Map<String, sync_ir::sync::Effects>,
) {
    use crate::api_entry::EntryMode;
    match entry_mode {
        EntryMode::ExplicitEntry { name, .. } if name != "main" => {
            let mut mf = FnBuilder::new("main", "normal");
            mf.emit("a", Op::Func { func: name.clone(), args: vec![], dst: None }, None);
            mf.emit("b", Op::Return { value: None }, None);
            functions.push(mf.finish(locations));
            effects_map.insert("main".into(), sync_ir::sync::Effects::default());
        }
        EntryMode::LibService {
            standalone_runners,
            synth_clients,
            ..
        } => {
            let mut mf = FnBuilder::new("main", "normal");
            for (i, r) in standalone_runners.iter().enumerate() {
                mf.emit(
                    format!("run{i}"),
                    Op::Func { func: r.clone(), args: vec![], dst: None },
                    None,
                );
            }
            for (i, c) in synth_clients.iter().enumerate() {
                let mut cf = FnBuilder::new(&c.name, "normal");
                for (j, callee) in c.callees.iter().enumerate() {
                    if j + 1 < c.callees.len() {
                        cf.emit(
                            format!("br{j}"),
                            Op::Branch {
                                nondeterministic: true,
                                cond: "0 == 0".into(),
                                then: format!("c{j}"),
                                else_target: if j + 2 < c.callees.len() {
                                    format!("br{}", j + 1)
                                } else {
                                    format!("c{}", j + 1)
                                },
                            },
                            None,
                        );
                    }
                    cf.emit(
                        format!("c{j}"),
                        Op::Func { func: callee.clone(), args: vec![], dst: None },
                        None,
                    );
                    cf.emit(format!("g{j}"), Op::Goto { target: "done".into() }, None);
                }
                cf.emit("done", Op::Return { value: None }, None);
                functions.push(cf.finish(locations));
                effects_map.insert(c.name.clone(), sync_ir::sync::Effects::default());
                mf.emit(
                    format!("sp{i}"),
                    Op::Spawn { func: c.name.clone(), args: vec![], handle: format!("hc{i}") },
                    None,
                );
            }
            for i in 0..synth_clients.len() {
                mf.emit(format!("jn{i}"), Op::Join { handle: format!("hc{i}") }, None);
            }
            mf.emit("ret", Op::Return { value: None }, None);
            functions.push(mf.finish(locations));
            effects_map.insert("main".into(), sync_ir::sync::Effects::default());
        }
        EntryMode::PureLibraryFallback => {
            let mut mf = FnBuilder::new("main", "normal");
            mf.emit("ret", Op::Return { value: None }, None);
            functions.push(mf.finish(locations));
            effects_map.insert("main".into(), sync_ir::sync::Effects::default());
        }
        _ => {}
    }
}

/// Materialize `Resource` declarations and `Protection` mappings from lowerer tables.
#[allow(clippy::too_many_arguments)]
pub fn finalize_resources(
    resources: &mut Set<String>,
    kinds: &Map<String, &'static str>,
    barrier_counts: &Map<String, Option<i64>>,
    semaphore_counts: &Map<String, Option<i64>>,
    used_channels: &Set<String>,
    channel_caps: &Map<String, Option<i64>>,
    std_mpsc_used_span: Option<SourceSpan>,
    atomics: &Map<String, bool>,
    atomic_initials: &Map<String, i64>,
    bool_locks: &Set<(String, Option<String>)>,
    bool_initial: &Map<String, i64>,
    numeric_locks: &Set<(String, Option<String>)>,
    numeric_initial: &Map<String, i64>,
    field_initial: &Map<String, Vec<i64>>,
    facts: &mut sync_ir::sync::MirFacts,
) -> (Vec<Resource>, Vec<Protection>) {
    let mut defs: Vec<Resource> = resources
        .iter()
        .map(|r| match kinds.get(r).copied().unwrap_or("Mutex") {
            "Barrier" => {
                let count = barrier_counts.get(r).copied().flatten().unwrap_or_else(|| {
                    facts.soundness_boundary.unmodeled_ops.push(sync_ir::sync::UnmodeledOp {
                        reason: "unknown_barrier_count".into(),
                        span: Some(SourceSpan { file: String::new(), line: 0, col: 0, end_line: 0, end_col: 0 }),
                    });
                    1
                });
                res_counted_sync(r, "Barrier", count)
            }
            "Semaphore" => res_counted_sync(r, "Semaphore", semaphore_counts.get(r).copied().flatten().unwrap_or(1)),
            k => res_sync(r, k),
        })
        .collect();
    for chan_id in used_channels {
        if let Some(Some(cap)) = channel_caps.get(chan_id) {
            resources.insert(chan_id.clone());
            defs.push(res_channel(chan_id, *cap));
        } else {
            facts.soundness_boundary.alias_complete = false;
        }
    }
    if let Some(sp) = std_mpsc_used_span {
        facts.soundness_boundary.unmodeled_ops.push(sync_ir::sync::UnmodeledOp {
            reason: "channel_disconnect_semantics".into(),
            span: Some(sp),
        });
    }
    for (key, boolean) in atomics {
        resources.insert(key.clone());
        defs.push(res_atomic(key, *boolean, atomic_initials.get(key).copied().unwrap_or(0)));
    }
    let mut protection = Vec::new();
    for (boolean, locks, init_map) in [
        (true, bool_locks, bool_initial),
        (false, numeric_locks, numeric_initial),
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
            } else {
                init_map.get(r).copied().unwrap_or_else(|| {
                    facts.soundness_boundary.alias_complete = false;
                    0
                })
            };
            let key = format!("ready_{}_{}", r, field.as_deref().unwrap_or("value"));
            resources.insert(key.clone());
            defs.push(res_shared_var(&key, boolean, v));
            protection.push(Protection { var: key, lock: r.clone() });
        }
    }
    (defs, protection)
}

/// Returns `true` if any local function, associated fn, or closure references `Condvar`.
pub fn has_condvar_in_crate(tcx: rustc_middle::ty::TyCtxt<'_>) -> bool {
    tcx.mir_keys(()).iter().any(|id| {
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
    })
}

/// Record an `unmodeled_ops` entry in `MirFacts`.
pub fn push_unsupported(f: &mut sync_ir::sync::MirFacts, reason: &str, pos: &SourceSpan) {
    f.soundness_boundary
        .unmodeled_ops
        .push(sync_ir::sync::UnmodeledOp {
            reason: reason.into(),
            span: Some(pos.clone()),
        });
}

/// Map a lock kind + method pair to its SyncIR `Op`.
pub fn lock_op(
    kind: crate::primitives::LockKind,
    method: crate::primitives::LockMethod,
    resource: String,
) -> Op {
    use crate::primitives::{LockKind, LockMethod};
    match (kind, method) {
        (LockKind::RwLock, LockMethod::Read | LockMethod::TryRead) => Op::RwLockRead { resource },
        (LockKind::RwLock, LockMethod::Write | LockMethod::TryWrite) => Op::RwLockWrite { resource },
        _ => Op::MutexLock { resource },
    }
}

/// Seed debug variable names and parameter aliases for unreachable library functions.
pub fn seed_unreachable_aliases<'tcx>(
    body: &rustc_middle::mir::Body<'tcx>,
    aliases: &mut Map<rustc_middle::mir::Local, String>,
) {
    use rustc_middle::mir::VarDebugInfoContents;
    for info in &body.var_debug_info {
        if let VarDebugInfoContents::Place(p) = info.value
            && p.projection.is_empty()
            && crate::primitives::is_sync_resource_ty(&body.local_decls[p.local].ty.peel_refs().to_string())
        {
            aliases.insert(p.local, crate::lower::sanitize_name(info.name.as_str()));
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

/// Pre-populate initial resource metadata tables from `points_to::AllocMeta`.
pub fn seed_alloc_metadata(
    allocs_by_id: &Map<String, crate::points_to::AllocMeta>,
    atomic_initials: &mut Map<String, i64>,
    barrier_counts: &mut Map<String, Option<i64>>,
    semaphore_counts: &mut Map<String, Option<i64>>,
    channel_caps: &mut Map<String, Option<i64>>,
) {
    use crate::points_to::SyncKind;
    for (id, meta) in allocs_by_id {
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
}

/// Emit `Channel` / `Barrier` / `Semaphore` SyncIR operations at a call terminator.
#[allow(clippy::too_many_arguments)]
pub fn lower_counted_or_channel_call<'tcx>(
    tcx: rustc_middle::ty::TyCtxt<'tcx>,
    def_id: rustc_hir::def_id::DefId,
    body: &rustc_middle::mir::Body<'tcx>,
    bid: rustc_middle::mir::BasicBlock,
    prim: crate::primitives::PrimitiveOp,
    path: &str,
    fn_name: &str,
    args: &[rustc_span::Spanned<rustc_middle::mir::Operand<'tcx>>],
    destination: rustc_middle::mir::Place<'tcx>,
    binding: Option<String>,
    bdyn: bool,
    pos: &SourceSpan,
    cur_lbl: &str,
    line: &mut usize,
    fb: &mut FnBuilder,
    const_locals: &Map<rustc_middle::mir::Local, sync_ir::sync::Expr>,
    allocs_by_site: &Map<(crate::points_to::DefKey, rustc_middle::mir::BasicBlock), crate::points_to::AllocMeta>,
    resources: &mut Set<String>,
    kinds: &mut Map<String, &'static str>,
    barrier_counts: &mut Map<String, Option<i64>>,
    semaphore_counts: &mut Map<String, Option<i64>>,
    used_channels: &mut Set<String>,
    std_mpsc_used_span: &mut Option<SourceSpan>,
    sem_permits: &mut Map<rustc_middle::mir::Local, String>,
    deferred_sem: &mut Map<rustc_middle::mir::Local, String>,
    deferred: &mut Set<rustc_middle::mir::Local>,
    aliases: &mut Map<rustc_middle::mir::Local, String>,
    sync_sites: &mut Vec<(String, String, SourceSpan)>,
    eff: &mut sync_ir::sync::Effects,
    facts: &mut sync_ir::sync::MirFacts,
) {
    use crate::const_eval;
    use crate::points_to::def_key;
    use crate::primitives::{BarrierMethod, ChannelLib, ChannelMethod, PrimitiveOp, SemaphoreMethod};
    use sync_ir::sync::UnmodeledOp;

    let push_unsupported = |f: &mut sync_ir::sync::MirFacts, reason: &str| {
        f.soundness_boundary.unmodeled_ops.push(UnmodeledOp {
            reason: reason.into(),
            span: Some(pos.clone()),
        });
    };

    match prim {
        PrimitiveOp::Channel { lib, method } => match method {
            ChannelMethod::BoundedNew => {
                if args
                    .first()
                    .and_then(|a| const_eval::eval_local_or_operand_i64(tcx, def_id, body, &a.node, const_locals))
                    .is_none()
                {
                    push_unsupported(facts, "unbounded_or_dynamic_channel");
                }
            }
            ChannelMethod::UnboundedNew => push_unsupported(facts, "unbounded_or_dynamic_channel"),
            ChannelMethod::OneshotNew => {}
            _ => {
                eff.sync_effects.insert(path.into());
                sync_sites.push((fn_name.into(), path.into(), pos.clone()));
                if let Some(cid) = binding.filter(|_| !bdyn) {
                    used_channels.insert(cid.clone());
                    if lib == ChannelLib::StdMpsc && std_mpsc_used_span.is_none() {
                        *std_mpsc_used_span = Some(pos.clone());
                    }
                    if matches!(method, ChannelMethod::Send | ChannelMethod::TrySend) {
                        if let Some(v) = args.get(1).and_then(|a| {
                            const_eval::eval_local_or_operand_i64(tcx, def_id, body, &a.node, const_locals)
                        }) {
                            fb.emit_at(cur_lbl, line, Op::ChannelSend { channel: cid, value: v.to_string() }, pos, None);
                        } else {
                            push_unsupported(facts, "nonconstant_channel_payload");
                        }
                    } else {
                        fb.emit_at(cur_lbl, line, Op::ChannelRecv { channel: cid, dst: "_".into() }, pos, None);
                    }
                } else {
                    facts.soundness_boundary.alias_complete = false;
                }
            }
        },
        PrimitiveOp::Barrier { method: BarrierMethod::New } => {
            if let Some(c) = args
                .first()
                .and_then(|a| const_eval::eval_local_or_operand_i64(tcx, def_id, body, &a.node, const_locals))
            {
                if let Some(meta) = allocs_by_site.get(&(def_key(def_id), bid)) {
                    barrier_counts.insert(meta.id.clone(), Some(c));
                }
            } else {
                push_unsupported(facts, "dynamic_barrier_count");
            }
        }
        PrimitiveOp::Barrier { method: BarrierMethod::Wait } => {
            sync_sites.push((fn_name.into(), path.into(), pos.clone()));
            eff.sync_effects.insert(path.into());
            if let Some(bn) = binding.filter(|_| !bdyn) {
                resources.insert(bn.clone());
                kinds.insert(bn.clone(), "Barrier");
                fb.emit_at(cur_lbl, line, Op::BarrierWait { resource: bn }, pos, None);
            } else {
                facts.soundness_boundary.alias_complete = false;
            }
        }
        PrimitiveOp::Semaphore { method: SemaphoreMethod::New } => {
            if let Some(c) = args
                .first()
                .and_then(|a| const_eval::eval_local_or_operand_i64(tcx, def_id, body, &a.node, const_locals))
            {
                if let Some(meta) = allocs_by_site.get(&(def_key(def_id), bid)) {
                    semaphore_counts.insert(meta.id.clone(), Some(c));
                }
            } else {
                push_unsupported(facts, "dynamic_semaphore_permits");
            }
        }
        PrimitiveOp::Semaphore { method } => {
            sync_sites.push((fn_name.into(), path.into(), pos.clone()));
            eff.sync_effects.insert(path.into());
            if let Some(sn) = binding.filter(|_| !bdyn) {
                resources.insert(sn.clone());
                kinds.insert(sn.clone(), "Semaphore");
                if method == SemaphoreMethod::Acquire {
                    sem_permits.insert(destination.local, sn.clone());
                    aliases.insert(destination.local, sn.clone());
                    fb.emit_at(cur_lbl, line, Op::SemaphoreAcquire { resource: sn, count: Some(1) }, pos, None);
                } else if method == SemaphoreMethod::TryAcquire {
                    deferred_sem.insert(destination.local, sn.clone());
                    deferred.insert(destination.local);
                    aliases.insert(destination.local, sn);
                } else {
                    let c = args
                        .get(1)
                        .and_then(|a| const_eval::eval_local_or_operand_i64(tcx, def_id, body, &a.node, const_locals))
                        .unwrap_or(1);
                    fb.emit_at(cur_lbl, line, Op::SemaphoreRelease { resource: sn, count: Some(c) }, pos, None);
                }
            } else {
                facts.soundness_boundary.alias_complete = false;
            }
        }
        _ => {}
    }
}

/// Build a single-module `sync_ir::ast::Program` preserving the v1/v2 wire contract.
pub fn build_program(
    entry: impl Into<String>,
    resources_names: &Set<String>,
    fn_names: Vec<String>,
    defs: Vec<Resource>,
    protection: Vec<Protection>,
    mut functions: Vec<Function>,
    calls: &Map<String, Vec<(String, SourceSpan)>>,
) -> Program {
    erase_forwarding_closures(&mut functions, calls);
    let mut provides_functions = fn_names;
    for f in &functions {
        if !provides_functions.contains(&f.name) {
            provides_functions.push(f.name.clone());
        }
    }
    Program {
        program: "mir".into(),
        version: "3.5.0".into(),
        entry: entry.into(),
        modules: vec![Module {
            name: "main".into(),
            provides: NameSet {
                resources: resources_names.iter().cloned().collect(),
                functions: provides_functions,
                types: Vec::new(),
            },
            requires: RequireSet::default(),
            types: Vec::new(),
            resources: defs,
            protection,
            functions,
            req: Vec::new(),
        }],
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_sids_rewrites_targets_and_records_locations() {
        let mut fb = FnBuilder::new("worker", "normal");
        let span = SourceSpan {
            file: "src/main.rs".into(),
            line: 10,
            col: 5,
            end_line: 10,
            end_col: 12,
        };
        fb.emit(
            "bb0",
            Op::Branch {
                nondeterministic: false,
                cond: "flag == true".into(),
                then: "bb1".into(),
                else_target: "bb2".into(),
            },
            Some(span.clone()),
        );
        fb.emit("bb1", Op::Goto { target: "bb2".into() }, None);
        fb.emit("bb2", Op::Return { value: None }, None);
        let mut locs = Map::new();
        let f = fb.finish(&mut locs);
        assert_eq!(f.body[0].sid, "s0");
        assert_eq!(f.body[1].sid, "s1");
        assert_eq!(f.body[2].sid, "s2");
        assert!(matches!(
            &f.body[0].op,
            Op::Branch { then, else_target, .. } if then == "s1" && else_target == "s2"
        ));
        assert!(matches!(&f.body[1].op, Op::Goto { target } if target == "s2"));
        assert!(locs.contains_key("main::worker::s0"));
    }

    #[test]
    fn erases_single_callee_forwarding_closure_on_spawn() {
        let mut main_fb = FnBuilder::new("main", "normal");
        main_fb.emit(
            "a",
            Op::Spawn {
                func: "main__closure_0".into(),
                args: vec![],
                handle: "h0".into(),
            },
            None,
        );
        main_fb.emit("b", Op::Join { handle: "h0".into() }, None);
        main_fb.emit("c", Op::Return { value: None }, None);

        let mut clo_fb = FnBuilder::new("main__closure_0", "normal");
        clo_fb.emit(
            "a",
            Op::Func {
                func: "real_worker".into(),
                args: vec![],
                dst: None,
            },
            None,
        );
        clo_fb.emit("b", Op::Return { value: None }, None);

        let mut locs = Map::new();
        let mut calls = Map::new();
        calls.insert(
            "main__closure_0".into(),
            vec![(
                "real_worker".into(),
                SourceSpan {
                    file: "src/main.rs".into(),
                    line: 1,
                    col: 1,
                    end_line: 1,
                    end_col: 1,
                },
            )],
        );
        let prog = build_program(
            "main::main",
            &Set::new(),
            vec!["main".into(), "main__closure_0".into()],
            vec![],
            vec![],
            vec![main_fb.finish(&mut locs), clo_fb.finish(&mut locs)],
            &calls,
        );
        assert!(matches!(
            &prog.modules[0].functions[0].body[0].op,
            Op::Spawn { func, .. } if func == "real_worker"
        ));
    }
}
