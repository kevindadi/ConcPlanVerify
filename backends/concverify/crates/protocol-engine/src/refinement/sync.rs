//! Weak simulation over two complete colored graphs. Local control steps
//! stutter. Observable labels retain the role, operation and binding phase.
use crate::engine::{
    graph::{ExploreOptions, explore_system},
    hln::UnipnEngine,
};
use crate::sem::{
    outcome::{AnalysisBounds, Outcome},
    program,
    system::TransitionSystem,
};
use petri_core::analysis::refinement::{StutteringResult, check_stuttering_refinement};
use sync_ir::{ast::Op, sync::SyncIR};

struct Graph {
    edges: Vec<(usize, usize, Option<String>)>,
    blocked: Vec<bool>,
    held: Vec<bool>,
}

fn graph(ir: &SyncIR, bounds: &AnalysisBounds) -> Result<Graph, Outcome> {
    if !ir.facts.soundness_boundary.complete() {
        return Err(Outcome::Unknown);
    }
    let mut p = ir.program.clone();
    if p.has_structured_bodies() {
        p.ensure_lowered().map_err(|_| Outcome::Invalid)?;
    }
    if !sync_ir::validate::validate(&p).valid {
        return Err(Outcome::Invalid);
    }
    let sem = program::lower(&p).map_err(|_| Outcome::Unsupported)?;
    if !sem.unsupported().is_empty() {
        return Err(Outcome::Unsupported);
    }
    let net = UnipnEngine::new(&sem, bounds.clone());
    let out = explore_system(
        &net,
        bounds,
        &ExploreOptions {
            enable_por: false,
            ..Default::default()
        },
    );
    if out.init_error.is_some()
        || out.truncated
        || !out.boundary_events.is_empty()
        || !out.frontier_states.is_empty()
        || !out.unsupported.is_empty()
        || !out.invalid.is_empty()
    {
        return Err(Outcome::Unknown);
    }
    let mut g = Graph {
        edges: vec![],
        blocked: vec![],
        held: vec![],
    };
    for (i, state) in out.graph.states.iter().enumerate() {
        let successors = &out.graph.edges[i];
        g.blocked
            .push(successors.is_empty() && !net.is_finished(state));
        g.held
            .push(state.all_tokens().any(|(_, t)| !t.held_locks.is_empty()));
        for (j, step) in successors {
            let f = sem.function(step.origin.function);
            let module = sem.module_name(f.module);
            let label = if let Some(k) = step.origin.sid {
                let sid = &f.body.get(k).ok_or(Outcome::Unknown)?.sid;
                let (_, func) = p.lookup_function(module, &f.name).ok_or(Outcome::Unknown)?;
                let stmt = func
                    .body
                    .iter()
                    .find(|s| s.sid == *sid)
                    .ok_or(Outcome::Unknown)?;
                match stmt.op {
                    Op::Nop
                    | Op::Goto { .. }
                    | Op::AssignLocal { .. }
                    | Op::Branch { .. }
                    | Op::Switch { .. }
                        if stmt.milestone.is_none() =>
                    {
                        None
                    }
                    _ => Some(
                        serde_json::to_string(&(
                            module,
                            &f.name,
                            step.thread,
                            step.origin.phase,
                            &stmt.op,
                            &stmt.milestone,
                        ))
                        .map_err(|_| Outcome::Invalid)?,
                    ),
                }
            } else {
                None
            };
            g.edges.push((i, *j, label));
        }
    }
    Ok(g)
}

pub fn compare(
    implementation: &SyncIR,
    specification: &SyncIR,
    bounds: &AnalysisBounds,
) -> Result<StutteringResult<String>, Outcome> {
    let a = graph(implementation, bounds)?;
    let b = graph(specification, bounds)?;
    let edges = a
        .edges
        .into_iter()
        .enumerate()
        .map(|(k, (i, j, l))| (i, j, l, k))
        .collect::<Vec<_>>();
    Ok(check_stuttering_refinement(
        a.blocked.len(),
        0,
        &edges,
        b.blocked.len(),
        0,
        &b.edges,
        |i| a.blocked[i],
        |i| b.blocked[i],
        |i| a.held[i],
        false,
    ))
}
