//! Weak simulation over two complete colored graphs. Local control steps
//! stutter. Observable labels pair operations with canonical resources.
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

fn graph(
    map: Option<&serde_json::Value>,
    ir: &SyncIR,
    bounds: &AnalysisBounds,
    is_impl: bool,
) -> Result<Graph, Outcome> {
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
    let terminal = out.graph.states.len();
    let mut g = Graph {
        edges: vec![],
        blocked: vec![],
        held: vec![],
    };
    for (i, state) in out.graph.states.iter().enumerate() {
        let successors = &out.graph.edges[i];
        // A terminating implementation must match termination in the design.
        if net.is_finished(state) {
            g.edges.push((i, terminal, Some("complete".into())));
        }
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
                // Calls, closures, joins and scope scaffolding stutter. Spawn and join
                // constraints are still enforced by the two independently explored nets.
                match &stmt.op {
                    Op::WriteShared { .. } | Op::ReadShared { .. } => None,
                    op => {
                        if let Some(resource) = op.resource_name() {
                            let short = resource.rsplit("::").next().unwrap();
                            let key = if is_impl {
                                let field = short.strip_prefix("lock_").unwrap_or(short);
                                let mapped = map
                                    .and_then(|m| m["resources"].as_array())
                                    .and_then(|rows| rows.iter().find(|r| r["field"] == field))
                                    .and_then(|r| r["fqn"].as_str());
                                mapped.and_then(|x| x.rsplit("::").next()).unwrap_or(field)
                            } else {
                                short
                            };
                            let wire = serde_json::to_value(op).map_err(|_| Outcome::Invalid)?;
                            Some(format!(
                                "{}:{key}",
                                wire["kind"].as_str().ok_or(Outcome::Invalid)?
                            ))
                        } else {
                            None
                        }
                    }
                }
            } else {
                None
            };
            g.edges.push((i, *j, label));
        }
    }
    g.blocked.push(false);
    g.held.push(false);
    Ok(g)
}

pub fn compare(
    implementation: &SyncIR,
    specification: &SyncIR,
    bounds: &AnalysisBounds,
) -> Result<StutteringResult<String>, Outcome> {
    compare_mapped(implementation, specification, bounds, None)
}
pub fn compare_mapped(
    implementation: &SyncIR,
    specification: &SyncIR,
    bounds: &AnalysisBounds,
    map: Option<&serde_json::Value>,
) -> Result<StutteringResult<String>, Outcome> {
    let a = graph(map, implementation, bounds, true)?;
    let b = graph(None, specification, bounds, false)?;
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
