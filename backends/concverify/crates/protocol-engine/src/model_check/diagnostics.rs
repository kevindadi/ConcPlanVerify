use std::collections::{BTreeMap, BTreeSet, HashSet};
use std::path::Path;
use sync_ir::sync::SourceSpan;


use crate::engine::graph::StateGraph;
use crate::sem::ids::FunctionId;
use crate::sem::outcome::{
    BoundaryEvent, Invalid, Outcome, Phase, StepLabel, Unsupported,
};
use crate::sem::program::{SemOp, SemProgram};
use crate::sem::system::{
    DoomState, DoomThread,
    TransitionSystem,
};
use petri_core::analysis::obligations::BugKind;

use super::{CausalStep, CirStatementRef, DiagnosticRecord, TimelineStep, VerificationReport};

pub(super) fn report_early(
    outcome: Outcome,
    unsupported: Vec<Unsupported>,
    invalid: Vec<Invalid>,
    boundary_events: Vec<BoundaryEvent>,
) -> VerificationReport {
    VerificationReport {
        outcome,
        complete: false,
        states_explored: 0,
        transitions_explored: 0,
        properties: Vec::new(),
        diagnostics: Vec::new(),
        boundary_events,
        unsupported,
        invalid,
        model_fingerprint: String::new(),
        contract_fingerprint: String::new(),
        assumptions: Default::default(),
        bounds: crate::sem::outcome::AnalysisBounds::default(),
        analysis_started: false,
        por_requested: false,
        por_effective: false,
        por_disabled_reason: None,
        por_pruned_transitions: 0,
        truncated: false,
        truncation_reason: None,
        frontier_state_count: 0,
    }
}

pub(super) fn frontier_reachable_set<S>(graph: &StateGraph<S>) -> HashSet<usize> {
    let roots = graph.frontier_states();
    if roots.is_empty() {
        HashSet::new()
    } else {
        reverse_reachable(graph, &roots)
    }
}

#[allow(clippy::too_many_arguments)]

pub(super) fn reverse_reachable<S>(graph: &StateGraph<S>, roots: &[usize]) -> HashSet<usize> {
    let mut rev: Vec<Vec<usize>> = vec![Vec::new(); graph.states.len()];
    for (i, edges) in graph.edges.iter().enumerate() {
        for (target, _) in edges {
            rev[*target].push(i);
        }
    }
    let mut seen: HashSet<usize> = roots.iter().copied().collect();
    let mut stack: Vec<usize> = roots.to_vec();
    while let Some(i) = stack.pop() {
        for &p in &rev[i] {
            if seen.insert(p) {
                stack.push(p);
            }
        }
    }
    seen
}

pub(super) fn counterexample<S>(graph: &StateGraph<S>, idx: usize) -> Vec<StepLabel> {
    let mut labels = Vec::new();
    let mut cur = idx;
    while let Some((parent, label)) = &graph.pred[cur] {
        labels.push(label.clone());
        cur = *parent;
    }
    labels.reverse();
    labels
}

#[allow(clippy::too_many_arguments)]
pub(super) fn make_diagnostic<S: TransitionSystem>(
    system: &S,
    program: &SemProgram,
    graph: &StateGraph<S::State>,
    id: &str,
    outcome: Outcome,
    message: &str,
    idx: usize,
    complete: bool,
) -> DiagnosticRecord {
    let state = &graph.states[idx];
    let instances = system.instances(state);
    let blocked = system.blocked(state);
    let cir_statements = instances
        .iter()
        .map(|i| cir_ref(program, i.function, i.sid))
        .collect();
    let ce = counterexample(graph, idx);
    let ce_names = ce.iter().map(|label| render_step_label(program, label)).collect();
    let causal_trace = fold_causal_trace(program, &ce);
    let doom_state = system.doom_snapshot(state);
    let mut hints = Vec::new();
    hints.extend(doom_hints(&doom_state));
    let is_deadlock = message.contains("deadlock") || id == "deadlock-free";
    let triage_category = Some(classify_triage(id, None, &doom_state, false, is_deadlock));
    DiagnosticRecord {
        property: id.into(),
        outcome,
        message: message.into(),
        complete,
        counterexample: ce,
        final_instances: instances,
        blocked,
        cir_statements,
        proven_facts: vec![
            format!(
                "reached a counterexample state after {} step(s)",
                graph.depth[idx]
            ),
            format!("explored {} reachable states", graph.states.len()),
        ],
        repair_hints: hints,
        counterexample_names: ce_names,
        doom_state,
        causal_trace,
        interleaving_timeline: Vec::new(),
        triage_category,
    }
}

/// Reachable state with the most blocked threads, if any (for a doom summary).
pub(super) fn best_doom_index<S: TransitionSystem>(system: &S, graph: &StateGraph<S::State>) -> Option<usize> {
    (0..graph.states.len())
        .max_by_key(|&i| system.blocked(&graph.states[i]).len())
        .filter(|&i| !system.blocked(&graph.states[i]).is_empty())
}

/// `(counterexample names, doom state, hints)` for an optional state index.
pub(super) fn doom_view<S: TransitionSystem>(
    system: &S,
    graph: &StateGraph<S::State>,
    idx: Option<usize>,
) -> (Vec<String>, DoomState, Vec<String>) {
    match idx {
        Some(i) => {
            let doom = system.doom_snapshot(&graph.states[i]);
            let names = counterexample(graph, i)
                .iter()
                .map(|l| {
                    let f = system.program().function(l.origin.function);
                    let sid = l
                        .origin
                        .sid
                        .and_then(|j| f.body.get(j))
                        .map(|s| s.sid.as_str())
                        .unwrap_or("-");
                    format!("{}::{}::{}", system.program().module_name(f.module), f.name, sid)
                })
                .collect();
            let hints = doom_hints(&doom);
            (names, doom, hints)
        }
        None => (Vec::new(), DoomState::default(), Vec::new()),
    }
}

/// `module::function::sid` for a step label.
pub(super) fn render_step_label(program: &SemProgram, label: &StepLabel) -> String {
    let f = program.function(label.origin.function);
    let sid = label
        .origin
        .sid
        .and_then(|i| f.body.get(i))
        .map(|s| s.sid.as_str())
        .unwrap_or("-");
    format!("{}::{}::{}", program.module_name(f.module), f.name, sid)
}

/// Templated hints derived from the doom state (lock/semaphore cycles, waits).
pub(super) fn doom_hints(doom: &DoomState) -> Vec<String> {
    let mut hints = Vec::new();
    let waiters: std::collections::HashMap<&str, &DoomThread> = doom
        .threads
        .iter()
        .filter_map(|t| t.waiting_on.as_ref().and_then(|w| w.resource.as_deref()).map(|r| (r, t)))
        .collect();
    for t in &doom.threads {
        let Some(wait) = &t.waiting_on else { continue };
        let Some(wait_res) = wait.resource.as_deref() else { continue };
        for held in &t.holds {
            if let Some(other) = waiters.get(held.as_str()) {
                let other_holds = other.holds.iter().any(|h| h == wait_res);
                if other_holds {
                    hints.push(format!(
                        "thread {} (at {}) holds {} and waits on {}; thread {} (at {}) holds {} \
                         and waits on {} — unify the acquisition order, or release {} before \
                         waiting on {}",
                        t.entry_function,
                        t.at_sid.as_deref().unwrap_or("-"),
                        held,
                        wait_res,
                        other.entry_function,
                        other.at_sid.as_deref().unwrap_or("-"),
                        wait_res,
                        held,
                        held,
                        wait_res,
                    ));
                }
            }
        }
        if wait.kind == "condvar" {
            hints.push(format!(
                "thread {} (at {}) is waiting on condvar {}; ensure some runnable thread reaches \
                 the matching notify after the predicate is set",
                t.entry_function,
                t.at_sid.as_deref().unwrap_or("-"),
                wait_res,
            ));
        }
        if wait.kind == "barrier" {
            hints.push(format!(
                "thread {} (at {}) is waiting at barrier {}; ensure all parties reach barrier_wait",
                t.entry_function,
                t.at_sid.as_deref().unwrap_or("-"),
                wait_res,
            ));
        }
    }
    hints
}

pub(super) fn cir_ref(program: &SemProgram, function: FunctionId, sid: Option<usize>) -> CirStatementRef {
    let f = program.function(function);
    CirStatementRef {
        module: program.module_name(f.module).to_string(),
        function: f.name.clone(),
        sid: sid.and_then(|i| f.body.get(i).map(|s| s.sid.clone())),
    }
}

/// Canonical reachable-state projection for differential comparison.

pub(super) fn holds_all_hint(
    program: &crate::sem::program::SemProgram,
    goal: &crate::sem::system::Predicate,
) -> Option<String> {
    use crate::sem::system::Predicate;
    let names = |resources: &[crate::sem::ids::ResourceId]| {
        resources
            .iter()
            .map(|r| program.resource(*r).name.clone())
            .collect::<Vec<_>>()
            .join(", ")
    };
    match goal {
        Predicate::HoldsAll { func, resources } => Some(format!(
            "The design requires a reachable state in which `{}` holds all of [{}] simultaneously; no such state exists in this revision. Keep the nested acquisition; fix the defect by acquisition order, scope, or handshake instead of releasing early.",
            program.function(*func).name,
            names(resources)
        )),
        Predicate::NeverHoldsAll { func, resources } => Some(format!(
            "The design requires that no state exists in which `{}` holds all of [{}] simultaneously, but such a state is reachable in this revision. Break the nesting by acquisition order, scope, or handshake rather than adding unrelated statements.",
            program.function(*func).name,
            names(resources)
        )),
        _ => None,
    }
}

fn summarize_sem_op(program: &SemProgram, op: &SemOp, phase: Phase) -> Option<String> {
    let rname = |r: crate::sem::ids::ResourceId| {
        let res = program.resource(r);
        format!("{}::{}", program.module_name(res.module), res.name)
    };
    Some(match op {
        SemOp::Nop | SemOp::Goto { .. } => return None,
        SemOp::AssignLocal { .. } => return None,
        SemOp::Branch { .. } | SemOp::Switch { .. } => return None,
        SemOp::ReadShared { resource, .. } => format!("read_shared({})", rname(*resource)),
        SemOp::WriteShared { resource, .. } => format!("write_shared({})", rname(*resource)),
        SemOp::AtomicLoad { resource, ordering, .. } => {
            format!("atomic_load({}, {:?})", rname(*resource), ordering)
        }
        SemOp::AtomicStore { resource, ordering, .. } => {
            format!("atomic_store({}, {:?})", rname(*resource), ordering)
        }
        SemOp::AtomicCas { resource, ordering, .. } => {
            format!("atomic_cas({}, {:?})", rname(*resource), ordering)
        }
        SemOp::MutexLock { resource } => format!("mutex_lock({}, {:?})", rname(*resource), phase),
        SemOp::MutexUnlock { resource } => format!("mutex_unlock({})", rname(*resource)),
        SemOp::RwLockRead { resource } => format!("rwlock_read({}, {:?})", rname(*resource), phase),
        SemOp::RwLockWrite { resource } => format!("rwlock_write({}, {:?})", rname(*resource), phase),
        SemOp::RwLockUnlock { resource } => format!("rwlock_unlock({})", rname(*resource)),
        SemOp::ChannelSend { channel, .. } => format!("channel_send({})", rname(*channel)),
        SemOp::ChannelRecv { channel, .. } => format!("channel_recv({})", rname(*channel)),
        SemOp::CondvarWait { condvar, lock } => {
            format!("condvar_wait({}, {}, {:?})", rname(*condvar), rname(*lock), phase)
        }
        SemOp::CondvarNotify { condvar } => format!("condvar_notify({})", rname(*condvar)),
        SemOp::CondvarNotifyAll { condvar } => format!("condvar_notify_all({})", rname(*condvar)),
        SemOp::SemaphoreAcquire { resource, .. } => format!("sem_acquire({})", rname(*resource)),
        SemOp::SemaphoreRelease { resource, .. } => format!("sem_release({})", rname(*resource)),
        SemOp::BarrierWait { resource } => format!("barrier_wait({})", rname(*resource)),
        SemOp::Call { func, .. } => {
            let cf = program.function(*func);
            format!("call({}::{})", program.module_name(cf.module), cf.name)
        }
        SemOp::Spawn { func, handle } => {
            let cf = program.function(*func);
            format!("spawn({}::{} -> {handle})", program.module_name(cf.module), cf.name)
        }
        SemOp::Scope { funcs } => format!("scope({} workers)", funcs.len()),
        SemOp::Join { handle } => format!("join({handle})"),
        SemOp::Return { .. } => return None,
        SemOp::SeqHole { id, writes, .. } => {
            if writes.is_empty() {
                format!("seq_hole({id})")
            } else {
                format!("seq_hole({id}, writes=[{}])", writes.join(","))
            }
        }
        SemOp::Unsupported { construct } => format!("unsupported({construct})"),
    })
}

/// Collapse flat lowered trace steps into concise SCIR-level causal steps.
pub(super) fn fold_causal_trace(program: &SemProgram, ce: &[StepLabel]) -> Vec<CausalStep> {
    let mut out = Vec::new();
    for label in ce {
        let f = program.function(label.origin.function);
        let role_fn = format!("{}::{}", program.module_name(f.module), f.name);
        let Some(sid_idx) = label.origin.sid else {
            continue;
        };
        let Some(stmt) = f.body.get(sid_idx) else {
            continue;
        };
        let action = match summarize_sem_op(program, &stmt.op, label.origin.phase) {
            Some(a) => a,
            None if stmt.milestone.is_some() => format!("milestone({})", stmt.milestone.as_deref().unwrap_or("")),
            None => continue,
        };
        out.push(CausalStep {
            seq: out.len() + 1,
            thread: label.thread.map(|t| t.0 as u32).unwrap_or(0),
            role_fn,
            scir_id: None,
            sid: stmt.sid.clone(),
            action,
            milestone: stmt.milestone.clone(),
            req: stmt.req.clone(),
        });
    }
    out
}

/// Read the trimmed 1-indexed source line referenced by `span`, if accessible.
pub fn read_source_line(base_dir: Option<&Path>, span: &SourceSpan) -> Option<String> {
    if span.file.is_empty() || span.line == 0 {
        return None;
    }
    let raw = Path::new(&span.file);
    let path = if raw.is_absolute() {
        raw.to_path_buf()
    } else if let Some(dir) = base_dir {
        dir.join(raw)
    } else {
        raw.to_path_buf()
    };
    let text = std::fs::read_to_string(path).ok()?;
    let line = text.lines().nth((span.line - 1) as usize)?.trim();
    (!line.is_empty()).then(|| line.to_string())
}

fn parse_action_resource(action: &str, prefix: &str) -> Option<(String, Option<String>)> {
    let inner = action.strip_prefix(prefix)?.strip_prefix('(')?.strip_suffix(')')?;
    let mut parts = inner.split(',').map(str::trim);
    let res = parts.next()?.to_string();
    let phase = parts.last().filter(|_| inner.contains(',')).map(str::to_string);
    Some((res, phase))
}

/// Enrich a folded `causal_trace` with `SourceSpan`, `source_line`, and running
/// per-thread `held_locks_after` (accounting for contention vs acquisition).
pub fn build_interleaving_timeline(
    causal_trace: &[CausalStep],
    locations: &BTreeMap<String, SourceSpan>,
    project_dir: Option<&Path>,
) -> Vec<TimelineStep> {
    let mut mutex_owner: BTreeMap<String, u32> = BTreeMap::new();
    let mut rw_writer: BTreeMap<String, u32> = BTreeMap::new();
    let mut rw_readers: BTreeMap<String, BTreeSet<u32>> = BTreeMap::new();
    let mut held_by_thread: BTreeMap<u32, Vec<String>> = BTreeMap::new();

    let push_lock = |held: &mut BTreeMap<u32, Vec<String>>, tid: u32, res: &str| {
        let v = held.entry(tid).or_default();
        if !v.iter().any(|x| x == res) {
            v.push(res.to_string());
        }
    };
    let remove_lock = |held: &mut BTreeMap<u32, Vec<String>>, tid: u32, res: &str| {
        if let Some(v) = held.get_mut(&tid) {
            v.retain(|x| x != res);
        }
    };

    let mut out = Vec::with_capacity(causal_trace.len());
    for (idx, step) in causal_trace.iter().enumerate() {
        let tid = step.thread;
        let act = step.action.as_str();
        if let Some((res, _)) = parse_action_resource(act, "mutex_lock") {
            if mutex_owner.get(&res).copied().is_none() {
                mutex_owner.insert(res.clone(), tid);
                push_lock(&mut held_by_thread, tid, &res);
            }
        } else if let Some((res, _)) = parse_action_resource(act, "mutex_unlock") {
            if mutex_owner.get(&res).copied() == Some(tid) {
                mutex_owner.remove(&res);
                remove_lock(&mut held_by_thread, tid, &res);
            }
        } else if let Some((res, _)) = parse_action_resource(act, "rwlock_read") {
            if rw_writer.get(&res).copied().is_none() {
                rw_readers.entry(res.clone()).or_default().insert(tid);
                push_lock(&mut held_by_thread, tid, &res);
            }
        } else if let Some((res, _)) = parse_action_resource(act, "rwlock_write") {
            let no_readers = rw_readers.get(&res).is_none_or(BTreeSet::is_empty);
            if rw_writer.get(&res).copied().is_none() && no_readers {
                rw_writer.insert(res.clone(), tid);
                push_lock(&mut held_by_thread, tid, &res);
            }
        } else if let Some((res, _)) = parse_action_resource(act, "rwlock_unlock") {
            if rw_writer.get(&res).copied() == Some(tid) {
                rw_writer.remove(&res);
                remove_lock(&mut held_by_thread, tid, &res);
            } else if let Some(rs) = rw_readers.get_mut(&res)
                && rs.remove(&tid)
            {
                remove_lock(&mut held_by_thread, tid, &res);
            }
        } else if let Some(inner) = act
            .strip_prefix("condvar_wait(")
            .and_then(|s| s.strip_suffix(')'))
        {
            let parts: Vec<&str> = inner.split(',').map(str::trim).collect();
            if parts.len() >= 3 {
                let lock = parts[1];
                let phase = parts[2];
                if phase == "Reacquire" {
                    if mutex_owner.get(lock).copied().is_none() {
                        mutex_owner.insert(lock.to_string(), tid);
                        push_lock(&mut held_by_thread, tid, lock);
                    }
                } else if mutex_owner.get(lock).copied() == Some(tid) {
                    mutex_owner.remove(lock);
                    remove_lock(&mut held_by_thread, tid, lock);
                }
            }
        }

        let loc_key = format!("{}::{}", step.role_fn, step.sid);
        let span = locations.get(&loc_key).cloned();
        let source_line = span
            .as_ref()
            .and_then(|sp| read_source_line(project_dir, sp));
        let held_locks_after = held_by_thread.get(&tid).cloned().unwrap_or_default();

        out.push(TimelineStep {
            step: idx + 1,
            thread: tid,
            role_fn: step.role_fn.clone(),
            sid: step.sid.clone(),
            action: step.action.clone(),
            span,
            source_line,
            held_locks_after,
        });
    }
    out
}

/// Populate `interleaving_timeline` on every diagnostic record in `report`.
pub fn enrich_report_timelines(
    report: &mut VerificationReport,
    locations: &BTreeMap<String, SourceSpan>,
    project_dir: Option<&Path>,
) {
    for diag in &mut report.diagnostics {
        if !diag.causal_trace.is_empty() {
            diag.interleaving_timeline =
                build_interleaving_timeline(&diag.causal_trace, locations, project_dir);
        }
    }
}

pub(super) fn classify_triage(
    _id: &str,
    bug: Option<BugKind>,
    doom: &DoomState,
    vacuous: bool,
    is_deadlock: bool,
) -> String {
    if vacuous {
        return "vacuous_implication".into();
    }
    if let Some(kind) = bug {
        return match kind {
            BugKind::DoubleLock => "double_lock".into(),
            BugKind::DataRace => "data_race".into(),
            BugKind::WeakOrderingHazard => "weak_ordering_hazard".into(),
            BugKind::LostWakeup | BugKind::WakeStarvation => "condvar_lost_wakeup".into(),
            BugKind::ResourceLeak => "resource_leak".into(),
            BugKind::Deadlock | BugKind::PartialDeadlock | BugKind::AcquireStarvation => {
                if has_lock_cycle(doom) {
                    "lock_order_deadlock".into()
                } else if doom.threads.iter().any(|t| {
                    t.waiting_on
                        .as_ref()
                        .is_some_and(|w| w.kind == "condvar")
                }) {
                    "condvar_lost_wakeup".into()
                } else {
                    "deadlock".into()
                }
            }
        };
    }
    if is_deadlock {
        if has_lock_cycle(doom) {
            return "lock_order_deadlock".into();
        }
        if doom.threads.iter().any(|t| {
            t.waiting_on
                .as_ref()
                .is_some_and(|w| w.kind == "condvar")
        }) {
            return "condvar_lost_wakeup".into();
        }
        return "deadlock".into();
    }
    "safety_or_liveness".into()
}

fn is_lock_wait_kind(kind: &str) -> bool {
    matches!(kind, "mutex" | "rwlock_read" | "rwlock_write" | "lock")
}

fn has_lock_cycle(doom: &DoomState) -> bool {
    let lock_waiters: std::collections::HashMap<&str, &DoomThread> = doom
        .threads
        .iter()
        .filter_map(|t| {
            let w = t.waiting_on.as_ref()?;
            if is_lock_wait_kind(&w.kind) {
                w.resource.as_deref().map(|r| (r, t))
            } else {
                None
            }
        })
        .collect();
    for t in &doom.threads {
        if let Some(w) = &t.waiting_on
            && is_lock_wait_kind(&w.kind)
            && let Some(wait_res) = w.resource.as_deref()
        {
            for held in &t.holds {
                if let Some(other) = lock_waiters.get(held.as_str())
                    && other.holds.iter().any(|h| h == wait_res)
                {
                    return true;
                }
            }
        }
    }
    false
}
