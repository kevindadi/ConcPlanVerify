mod diagnostics;
mod properties;

use std::hash::Hash;

use serde::{Deserialize, Serialize};

use crate::engine::graph::{ExploreOptions, explore_system};
use crate::engine::por::PorVisibility;
use crate::sem::outcome::{BackendError, BoundaryEvent, Invalid, Outcome, StepLabel, Unsupported};
use crate::sem::program::SemProgram;
use crate::sem::system::{BlockedRecord, DoomState, InstanceState, Predicate, TransitionSystem};

pub use crate::contract;
pub use crate::contract::patterns;
use crate::contract::{ContractError, ContractSpec, Preserved, Property, VerificationContract};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CirStatementRef {
    pub module: String,
    pub function: String,
    pub sid: Option<String>,
}

pub use diagnostics::{build_interleaving_timeline, enrich_report_timelines, read_source_line};

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TimelineStep {
    pub step: usize,
    pub thread: u32,
    pub role_fn: String,
    pub sid: String,
    pub action: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub span: Option<sync_ir::sync::SourceSpan>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_line: Option<String>,
    #[serde(default)]
    pub held_locks_after: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CausalStep {
    pub seq: usize,
    pub thread: u32,
    pub role_fn: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scir_id: Option<String>,
    pub sid: String,
    pub action: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub milestone: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub req: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct DiagnosticRecord {
    pub property: String,
    pub outcome: Outcome,
    pub message: String,
    pub complete: bool,
    pub counterexample: Vec<StepLabel>,
    pub final_instances: Vec<InstanceState>,
    pub blocked: Vec<BlockedRecord>,
    pub cir_statements: Vec<CirStatementRef>,
    /// Facts the search established (kept separate from hints).
    pub proven_facts: Vec<String>,
    /// Heuristic repair suggestions (never treated as proven).
    pub repair_hints: Vec<String>,
    /// Name-rendered counterexample steps (`module::function::sid`).
    #[serde(default)]
    pub counterexample_names: Vec<String>,
    /// Who holds/waits on what in the counterexample state.
    #[serde(default)]
    pub doom_state: DoomState,
    /// TraceMap/SCIR-folded causal step sequence filtering out internal branches/gotos.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub causal_trace: Vec<CausalStep>,
    /// Source-mapped interleaving timeline with running per-thread held locks.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub interleaving_timeline: Vec<TimelineStep>,
    /// Obligation-driven triage class (`lock_order_deadlock`, `condvar_lost_wakeup`, etc.).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub triage_category: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PropertyResult {
    pub id: String,
    pub outcome: Outcome,
    pub detail: String,
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub vacuous: bool,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub vacuous_antecedents: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub explanation: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kind: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub scope: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub complete: Option<bool>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub evidence_ref: Option<String>,
}

impl PropertyResult {
    fn simple(id: impl Into<String>, outcome: Outcome, detail: impl Into<String>) -> Self {
        PropertyResult {
            id: id.into(),
            outcome,
            detail: detail.into(),
            vacuous: false,
            vacuous_antecedents: Vec::new(),
            explanation: None,
            kind: None,
            scope: None,
            complete: None,
            evidence_ref: None,
        }
    }

    fn with_meta(
        mut self,
        kind: impl Into<String>,
        scope: &str,
        complete: bool,
        has_diagnostic: bool,
    ) -> Self {
        self.kind = Some(kind.into());
        self.scope = Some(scope.to_string());
        self.complete = Some(complete);
        self.evidence_ref = Some(if has_diagnostic {
            format!("diagnostic:{}", self.id)
        } else {
            format!("property:{}", self.id)
        });
        self
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct VerificationReport {
    pub outcome: Outcome,
    pub complete: bool,
    pub states_explored: usize,
    pub transitions_explored: usize,
    pub properties: Vec<PropertyResult>,
    pub diagnostics: Vec<DiagnosticRecord>,
    pub boundary_events: Vec<BoundaryEvent>,
    pub unsupported: Vec<Unsupported>,
    pub invalid: Vec<Invalid>,
    /// Hash of the program model actually analyzed.
    pub model_fingerprint: String,
    /// Hash of the symbolic contract document.
    pub contract_fingerprint: String,
    /// Semantic assumptions actually used.
    pub assumptions: crate::contract::Assumptions,
    /// Analysis bounds actually used (or requested, if analysis did not run).
    pub bounds: crate::sem::outcome::AnalysisBounds,
    /// False when the analysis never started (rejected config/invalid input),
    /// so the assumptions/bounds above are the *requested* values only.
    pub analysis_started: bool,
    /// Whether Partial-Order Reduction was requested (`--no-por` sets false).
    #[serde(default)]
    pub por_requested: bool,
    /// Whether POR was actually active during graph exploration.
    #[serde(default)]
    pub por_effective: bool,
    /// Explicit reason POR was disabled, when `por_effective` is false.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub por_disabled_reason: Option<String>,
    /// Number of enabled transitions pruned by POR across explored states.
    #[serde(default)]
    pub por_pruned_transitions: usize,
    /// True when state/depth/step bounds truncated exploration before fixpoint.
    #[serde(default)]
    pub truncated: bool,
    /// Explicit reason exploration truncated, if `truncated` is true.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub truncation_reason: Option<String>,
    /// Number of unexpanded / boundary frontier states left in the explored graph.
    #[serde(default)]
    pub frontier_state_count: usize,
}

impl VerificationReport {
    #[allow(dead_code)]
    fn failed(&self) -> bool {
        self.properties.iter().any(|p| p.outcome == Outcome::Fail)
    }
}

pub struct Reachability<S> {
    pub states: Vec<S>,
    pub edges: Vec<Vec<(usize, StepLabel)>>,
    pub boundary_events: Vec<BoundaryEvent>,
    pub unsupported: Vec<Unsupported>,
    pub invalid: Vec<Invalid>,
    pub truncated: bool,
}

impl<S: Clone + Eq + Hash> Reachability<S> {
    pub fn index_of(&self, state: &S) -> Option<usize> {
        self.states.iter().position(|s| s == state)
    }
}

/// Deterministically explore the reachable state graph up to the bounds.

/// Deterministically explore the reachable state graph up to the bounds.
pub fn explore<S: TransitionSystem>(
    system: &S,
    bounds: &crate::sem::outcome::AnalysisBounds,
) -> Reachability<S::State> {
    let opts = ExploreOptions {
        stop_on_boundary_limit: true,
        enable_por: false,
        por_visibility: PorVisibility::default(),
    };
    let out = explore_system(system, bounds, &opts);
    Reachability {
        states: out.graph.states,
        edges: out.graph.edges,
        boundary_events: out.boundary_events,
        unsupported: out.unsupported,
        invalid: out.invalid,
        truncated: out.truncated,
    }
}

fn ltl_uses_next(f: &petri_core::analysis::temporal::LtlFormula<Predicate>) -> bool {
    use petri_core::analysis::temporal::LtlFormula;
    match f {
        LtlFormula::Next { .. } => true,
        LtlFormula::True | LtlFormula::False | LtlFormula::Atom { .. } => false,
        LtlFormula::Not { arg } | LtlFormula::Eventually { arg } | LtlFormula::Always { arg } => {
            ltl_uses_next(arg)
        }
        LtlFormula::And { args } | LtlFormula::Or { args } => args.iter().any(ltl_uses_next),
        LtlFormula::Implies { lhs, rhs }
        | LtlFormula::Until { lhs, rhs }
        | LtlFormula::Release { lhs, rhs } => ltl_uses_next(lhs) || ltl_uses_next(rhs),
    }
}

fn ctl_uses_next(f: &petri_core::analysis::temporal::CtlFormula<Predicate>) -> bool {
    use petri_core::analysis::temporal::CtlFormula;
    match f {
        CtlFormula::Ex { .. } | CtlFormula::Ax { .. } => true,
        CtlFormula::True | CtlFormula::False | CtlFormula::Atom { .. } => false,
        CtlFormula::Not { arg }
        | CtlFormula::Ef { arg }
        | CtlFormula::Af { arg }
        | CtlFormula::Eg { arg }
        | CtlFormula::Ag { arg } => ctl_uses_next(arg),
        CtlFormula::And { args } | CtlFormula::Or { args } => args.iter().any(ctl_uses_next),
        CtlFormula::Implies { lhs, rhs }
        | CtlFormula::Eu { lhs, rhs }
        | CtlFormula::Au { lhs, rhs } => ctl_uses_next(lhs) || ctl_uses_next(rhs),
    }
}

fn collect_pred_visibility(p: &Predicate, vis: &mut PorVisibility) {
    match p {
        Predicate::FunctionCompleted { func }
        | Predicate::FunctionCompletedAtLeast { func, .. } => {
            vis.visible_functions.insert(*func);
        }
        Predicate::ScopeCompleted { func, sid } | Predicate::StatementReached { func, sid } => {
            vis.visible_sids.insert((*func, *sid));
        }
        Predicate::MilestoneReached { milestone, sites } => {
            vis.visible_milestones.insert(milestone.clone());
            for &(func, sid) in sites {
                vis.visible_sids.insert((func, sid));
            }
        }
        Predicate::HoldsAll { func, .. } | Predicate::NeverHoldsAll { func, .. } => {
            vis.visible_functions.insert(*func);
        }
        Predicate::Not(inner) => collect_pred_visibility(inner, vis),
        Predicate::And(ps) | Predicate::Or(ps) => {
            for sub in ps {
                collect_pred_visibility(sub, vis);
            }
        }
        _ => {}
    }
}

fn por_disabled_reason(contract: &VerificationContract, allow_por: bool) -> Option<String> {
    if !allow_por {
        return Some("disabled_by_caller (--no-por)".to_string());
    }
    let uses_next = contract.properties.iter().any(|p| match &p.property {
        Property::Ctl { formula, .. } => ctl_uses_next(formula),
        Property::Ltl { formula, .. } | Property::PatternLtl { formula, .. } => {
            ltl_uses_next(formula)
        }
        _ => false,
    });
    if uses_next {
        return Some("next_step_operator_present".to_string());
    }
    let has_branching = contract.properties.iter().any(|p| {
        matches!(
            p.property,
            Property::Ctl { .. } | Property::AlwaysReachable { .. }
        )
    });
    if has_branching {
        return Some("branching_time_ctl_or_ag_ef_property".to_string());
    }
    let has_fair_ltl = contract.properties.iter().any(|p| match &p.property {
        Property::Ltl { fairness, .. } | Property::PatternLtl { fairness, .. } => {
            !fairness.is_empty()
        }
        _ => false,
    });
    if has_fair_ltl {
        return Some("fair_ltl_fairness_constraints".to_string());
    }
    let has_branching_or_fair_health = contract.properties.iter().any(|p| match &p.property {
        Property::Health { checks, .. } => checks.iter().any(|k| {
            matches!(
                k,
                petri_core::analysis::obligations::BugKind::PartialDeadlock
                    | petri_core::analysis::obligations::BugKind::LostWakeup
                    | petri_core::analysis::obligations::BugKind::WakeStarvation
                    | petri_core::analysis::obligations::BugKind::AcquireStarvation
            )
        }),
        _ => false,
    });
    if has_branching_or_fair_health {
        return Some("health_branching_or_fair_obligation".to_string());
    }
    if contract
        .properties
        .iter()
        .any(|p| matches!(p.property, Property::ActionSequence { .. }))
    {
        return Some("action_sequence_order_property".to_string());
    }
    if contract
        .properties
        .iter()
        .any(|p| matches!(p.property, Property::BeforeCompletion { .. }))
    {
        return Some("before_completion_witness_property".to_string());
    }
    if contract
        .properties
        .iter()
        .any(|p| matches!(p.property, Property::ChannelDelivery { .. }))
    {
        return Some("channel_delivery_causality_property".to_string());
    }
    None
}

fn por_options_for_contract(
    contract: &VerificationContract,
    allow_por: bool,
) -> (ExploreOptions, Option<String>) {
    let reason = por_disabled_reason(contract, allow_por);
    let mut vis = PorVisibility::default();
    for pred in contract.predicates() {
        collect_pred_visibility(pred, &mut vis);
    }
    let opts = ExploreOptions {
        stop_on_boundary_limit: false,
        enable_por: reason.is_none(),
        por_visibility: vis,
    };
    (opts, reason)
}

/// Verify a program against a fixed contract with the given engine.
pub fn verify<S: TransitionSystem>(
    system: &S,
    contract: &VerificationContract,
) -> VerificationReport {
    verify_with_por(system, contract, true)
}

/// Verify a program against a fixed contract with configurable Partial-Order Reduction.
pub fn verify_with_por<S: TransitionSystem>(
    system: &S,
    contract: &VerificationContract,
    enable_por: bool,
) -> VerificationReport {
    let bounds = &contract.bounds;
    let program = system.program();
    let (opts, por_disabled_reason) = por_options_for_contract(contract, enable_por);
    let por_effective = opts.enable_por;

    let out = explore_system(system, bounds, &opts);
    if let Some(err) = out.init_error {
        let outcome = match err {
            BackendError::Unsupported(_) => Outcome::Unsupported,
            BackendError::Invalid(_) => Outcome::Invalid,
        };
        let mut r =
            diagnostics::report_early(outcome, out.unsupported, out.invalid, out.boundary_events);
        r.model_fingerprint = model_fingerprint(program);
        r.contract_fingerprint = contract_fingerprint(contract);
        r.assumptions = contract.assumptions.clone();
        r.bounds = contract.bounds.clone();
        r.por_requested = enable_por;
        r.por_effective = por_effective;
        r.por_disabled_reason = por_disabled_reason;
        return r;
    }

    let graph = out.graph;
    let truncated = out.truncated;
    let truncation_reason = out.truncation_reason;
    let frontier_state_count = out.frontier_states.len();
    let por_pruned_transitions = out.por_pruned_transitions;
    let unsupported = out.unsupported;
    let invalid = out.invalid;
    let boundary_events = out.boundary_events;
    let transitions_explored = out.transitions_explored;

    let complete =
        !truncated && boundary_events.is_empty() && unsupported.is_empty() && invalid.is_empty();

    let mut diagnostics = Vec::new();
    let mut results = Vec::new();

    for prop in &contract.properties {
        let diag_before = diagnostics.len();
        let result = properties::check_property(
            system,
            program,
            &graph,
            &prop.id,
            &prop.property,
            complete,
            &mut diagnostics,
        );
        let pkind = match &prop.property {
            Property::Safety { .. } => "safety",
            Property::DeadlockFree => "deadlock_free",
            Property::Reachability { .. } => "reachability",
            Property::AlwaysReachable { .. } => "always_reachable",
            Property::Unreachable { .. } => "unreachable",
            Property::Ctl { .. } => "ctl",
            Property::Ltl { .. } => "ltl",
            Property::PatternLtl { .. } => "pattern",
            Property::Health { .. } => "health",
            Property::BeforeCompletion { .. } => "before_completion",
            Property::ActionSequence { .. } => "action_sequence",
            Property::ChannelDelivery { .. } => "channel_delivery",
        };
        let has_diag = diagnostics.len() > diag_before;
        results.push(result.with_meta(pkind, "model", complete, has_diag));
    }

    // Preserved behaviour is checked as part of the contract: a violation is a
    // contract failure, reported under its explicit id or a synthetic property id.
    for preserved in &contract.preserved {
        let pid = preserved
            .id
            .clone()
            .unwrap_or_else(|| format!("preserved: {}", preserved.description));
        let diag_before = diagnostics.len();
        match &preserved.behavior {
            Preserved::Reachable(goal) => {
                let found = graph.states.iter().any(|s| system.satisfied(s, goal));
                let outcome = if found {
                    Outcome::Pass
                } else if complete {
                    Outcome::Fail
                } else {
                    Outcome::Unknown
                };
                if outcome == Outcome::Fail {
                    let mut hints = vec![
                        "restore the statement/thread that established this behaviour".to_string(),
                    ];
                    if let Some(hint) = diagnostics::holds_all_hint(program, goal) {
                        hints.push(hint);
                    }
                    diagnostics.push(DiagnosticRecord {
                        property: pid.clone(),
                        outcome,
                        message: format!(
                            "required behaviour '{}' is no longer reachable",
                            preserved.description
                        ),
                        complete,
                        counterexample: Vec::new(),
                        final_instances: Vec::new(),
                        blocked: Vec::new(),
                        cir_statements: Vec::new(),
                        proven_facts: vec![format!(
                            "explored {} reachable states",
                            graph.states.len()
                        )],
                        repair_hints: hints,
                        counterexample_names: Vec::new(),
                        doom_state: Default::default(),
                        causal_trace: Vec::new(),
                        interleaving_timeline: Vec::new(),
                        triage_category: Some("unreachable_goal".to_string()),
                    });
                }
                let has_diag = diagnostics.len() > diag_before;
                results.push(
                    PropertyResult::simple(
                        pid,
                        outcome,
                        format!("preserved reachability: {}", goal.description()),
                    )
                    .with_meta(
                        "preserved_reachable",
                        "model",
                        complete,
                        has_diag,
                    ),
                );
            }
            Preserved::Always(invariant) => {
                let violated = graph
                    .states
                    .iter()
                    .position(|s| !system.satisfied(s, invariant));
                let outcome = match violated {
                    Some(_) => Outcome::Fail,
                    None if complete => Outcome::Pass,
                    None => Outcome::Unknown,
                };
                if let Some(idx) = violated {
                    diagnostics.push(diagnostics::make_diagnostic(
                        system,
                        program,
                        &graph,
                        &pid,
                        Outcome::Fail,
                        "preserved invariant violated",
                        idx,
                        complete,
                    ));
                }
                let has_diag = diagnostics.len() > diag_before;
                results.push(
                    PropertyResult::simple(
                        pid,
                        outcome,
                        format!("preserved invariant: {}", invariant.description()),
                    )
                    .with_meta("preserved_always", "model", complete, has_diag),
                );
            }
        }
    }

    let mut outcome = Outcome::Pass;
    if !invalid.is_empty() {
        outcome = Outcome::Invalid;
    } else if !unsupported.is_empty() {
        outcome = Outcome::Unsupported;
    } else if results.iter().any(|p| p.outcome == Outcome::Fail) {
        outcome = Outcome::Fail;
    } else if results.iter().any(|p| p.outcome == Outcome::Unknown) || !complete {
        outcome = Outcome::Unknown;
    }

    let _ = transitions_explored;
    VerificationReport {
        outcome,
        complete,
        states_explored: graph.states.len(),
        transitions_explored,
        properties: results,
        diagnostics,
        boundary_events,
        unsupported,
        invalid,
        model_fingerprint: model_fingerprint(program),
        contract_fingerprint: contract_fingerprint(contract),
        assumptions: contract.assumptions.clone(),
        bounds: contract.bounds.clone(),
        analysis_started: true,
        por_requested: enable_por,
        por_effective,
        por_disabled_reason,
        por_pruned_transitions,
        truncated,
        truncation_reason,
        frontier_state_count,
    }
}

pub fn reachable_canonical<S: TransitionSystem>(
    system: &S,
    bounds: &crate::sem::outcome::AnalysisBounds,
) -> (Vec<String>, Vec<BoundaryEvent>) {
    let r = explore(system, bounds);
    let mut out: Vec<String> = r.states.iter().map(|s| system.canonical(s)).collect();
    out.sort();
    out.dedup();
    (out, r.boundary_events)
}

// ─────────────────── Unified checked verification entry ───────────────────

/// Which engine to run. Both are checked implementations; they must agree.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EngineKind {
    Petri,
}

fn fnv(s: &str) -> String {
    let mut h: u64 = 0xcbf29ce484222325;
    for b in s.as_bytes() {
        h ^= *b as u64;
        h = h.wrapping_mul(0x100000001b3);
    }
    format!("{h:016x}")
}

fn model_fingerprint(program: &SemProgram) -> String {
    let mut out = String::new();
    for m in program.functions() {
        out.push_str(&format!(
            "{}::{}:{};",
            program.module_name(m.module),
            m.name,
            m.body.len()
        ));
    }
    for r in program.resources() {
        out.push_str(&format!(
            "{}::{}/{:?};",
            program.module_name(r.module),
            r.name,
            r.kind
        ));
    }
    fnv(&out)
}

fn contract_fingerprint(contract: &VerificationContract) -> String {
    match serde_json::to_string(&contract.source) {
        Ok(s) => fnv(&s),
        Err(_) => String::new(),
    }
}

impl VerificationReport {
    fn synthetic(outcome: Outcome, complete: bool) -> Self {
        VerificationReport {
            outcome,
            complete,
            states_explored: 0,
            transitions_explored: 0,
            properties: Vec::new(),
            diagnostics: Vec::new(),
            boundary_events: Vec::new(),
            unsupported: Vec::new(),
            invalid: Vec::new(),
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
}

/// The single checked entry point: static validation, semantic supportability,
/// contract validation and rebinding, monitor derivation, exploration, and
/// property checking. CLI and repair reuse this.
pub fn verify_program(
    program: &sync_ir::ast::Program,
    spec: &ContractSpec,
    engine: EngineKind,
) -> VerificationReport {
    verify_program_with_por(program, spec, engine, true)
}

pub fn verify_program_with_por(
    program: &sync_ir::ast::Program,
    spec: &ContractSpec,
    engine: EngineKind,
    enable_por: bool,
) -> VerificationReport {
    let owned;
    let program = if program.has_structured_bodies() {
        let mut lowered = program.clone();
        if let Err(msg) = lowered.ensure_lowered() {
            let mut report = VerificationReport::synthetic(Outcome::Invalid, true);
            report.invalid.push(Invalid::new("E011", msg));
            report.assumptions = spec.assumptions.clone();
            report.bounds = (&spec.bounds).into();
            return report;
        }
        owned = lowered;
        &owned
    } else {
        program
    };

    let program_fp = fnv(&serde_json::to_string(program).unwrap_or_default());
    let contract_fp = fnv(&serde_json::to_string(spec).unwrap_or_default());

    let finish_meta = |mut report: VerificationReport| {
        report.model_fingerprint = program_fp.clone();
        report.contract_fingerprint = contract_fp.clone();
        // For early exits the analysis never ran; record the *requested*
        // configuration rather than a default that was never used.
        report.assumptions = spec.assumptions.clone();
        report.bounds = (&spec.bounds).into();
        report
    };

    // 1. Static validation.
    let static_report = sync_ir::validate::validate(program);
    if !static_report.valid {
        let mut report = VerificationReport::synthetic(Outcome::Invalid, true);
        report.invalid = static_report
            .diagnostics
            .iter()
            .filter(|d| d.severity == sync_ir::diagnostic::Severity::Error)
            .map(|d| {
                let inv = Invalid::new(d.code, d.message.clone());
                match &d.location {
                    Some(loc) => inv.at(loc),
                    None => inv,
                }
            })
            .collect();
        return finish_meta(report);
    }

    // 2. Lowering.
    let sem = match crate::sem::program::lower(program) {
        Ok(s) => s,
        Err(e) => {
            let mut report = VerificationReport::synthetic(Outcome::Invalid, true);
            let inv = Invalid::new("E100", e.to_string());
            report.invalid.push(match e.location() {
                Some(l) => inv.at(l),
                None => inv,
            });
            return finish_meta(report);
        }
    };

    // 3. Supportability of the program (including the entry).
    let mut unsupported = sem.unsupported().to_vec();
    let entry = sem.entry();
    let ef = sem.function(entry);
    if ef.is_nobody && !ef.is_transparent_nobody() {
        unsupported.push(Unsupported::new(
            "external entry function",
            "entry is body-less with declared effects, blocking, or a return",
        ));
    }
    if !unsupported.is_empty() {
        let mut report = VerificationReport::synthetic(Outcome::Unsupported, false);
        report.unsupported = unsupported;
        return finish_meta(report);
    }

    // 4. Contract validation and binding.
    let contract = match spec.resolve(&sem) {
        Ok(c) => c,
        Err(ContractError::Unsupported(m)) => {
            let mut report = VerificationReport::synthetic(Outcome::Unsupported, false);
            report.unsupported.push(Unsupported::new("contract", m));
            return finish_meta(report);
        }
        Err(ContractError::Invalid(m)) => {
            let mut report = VerificationReport::synthetic(Outcome::Invalid, true);
            report.invalid.push(Invalid::new("C001", m));
            return finish_meta(report);
        }
    };

    // 5. Monitors, exploration, properties.
    let monitor = crate::sem::monitor::MonitorConfig::from_predicates(contract.predicates());
    let report = match engine {
        EngineKind::Petri => {
            let e = crate::engine::hln::UnipnEngine::with_monitor(
                &sem,
                contract.bounds.clone(),
                monitor,
            );
            verify_with_por(&e, &contract, enable_por)
        }
    };
    finish_meta(report)
}

#[cfg(test)]
mod step2_tests {
    use super::*;

    #[test]
    fn por_reduces_local_interleavings_while_preserving_verdict() {
        let prog_json = r#"{
            "program": "por_local_bench",
            "version": "4.0.0",
            "entry": "main::main",
            "modules": [{
                "name": "main",
                "resources": [
                    {"name": "m", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "c", "kind": "var", "type": "Var", "base": {"Int": [0, 4]}, "init": 0}
                ],
                "protection": [{"var": "c", "lock": "m"}],
                "functions": [
                    {
                        "name": "worker",
                        "kind": "normal",
                        "locals": [{"name": "tmp", "type": "Int", "init": 0}],
                        "body": [
                            {"sid": "s1", "kind": "assign_local", "target": "tmp", "expr": "1"},
                            {"sid": "s2", "kind": "assign_local", "target": "tmp", "expr": "tmp + 1"},
                            {"sid": "s3", "kind": "assign_local", "target": "tmp", "expr": "tmp + 1"},
                            {"sid": "s4", "kind": "mutex_lock", "resource": "m"},
                            {"sid": "s5", "kind": "write_shared", "resource": "c", "expr": "c + 1"},
                            {"sid": "s6", "kind": "mutex_unlock", "resource": "m"},
                            {"sid": "s7", "kind": "return"}
                        ]
                    },
                    {
                        "name": "main",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "spawn", "func": "worker", "handle": "h1"},
                            {"sid": "s2", "kind": "spawn", "func": "worker", "handle": "h2"},
                            {"sid": "s3", "kind": "spawn", "func": "worker", "handle": "h3"},
                            {"sid": "s4", "kind": "join", "handle": "h1"},
                            {"sid": "s5", "kind": "join", "handle": "h2"},
                            {"sid": "s6", "kind": "join", "handle": "h3"},
                            {"sid": "s7", "kind": "return"}
                        ]
                    }
                ]
            }]
        }"#;
        let contract_json = r#"{
            "name": "por_bench",
            "properties": [
                {"id": "health", "kind": "health", "checks": ["deadlock", "data_race", "resource_leak"]},
                {"id": "reach_c3", "kind": "reachability", "goal": {"kind": "var_eq", "resource": "c", "value": 3}}
            ]
        }"#;
        let prog: sync_ir::ast::Program = serde_json::from_str(prog_json).unwrap();
        let spec: ContractSpec = serde_json::from_str(contract_json).unwrap();

        let without_por = verify_program_with_por(&prog, &spec, EngineKind::Petri, false);
        let with_por = verify_program_with_por(&prog, &spec, EngineKind::Petri, true);
        assert_eq!(
            without_por.outcome,
            Outcome::Pass,
            "{:?}",
            without_por.diagnostics
        );
        assert_eq!(
            with_por.outcome,
            Outcome::Pass,
            "{:?}",
            with_por.diagnostics
        );
        assert!(
            with_por.states_explored < without_por.states_explored,
            "expected POR to reduce states: with_por={} vs without_por={}",
            with_por.states_explored,
            without_por.states_explored
        );
    }

    #[test]
    fn weak_ordering_hazard_catches_relaxed_and_passes_release_acquire() {
        let make_prog = |store_ord: &str, load_ord: &str| -> sync_ir::ast::Program {
            let json = format!(
                r#"{{
                "program": "atomic_ord",
                "version": "4.0.0",
                "entry": "main::main",
                "modules": [{{
                    "name": "main",
                    "resources": [
                        {{"name": "flag", "kind": "var", "type": "Atomic", "base": "Bool", "init": false}},
                        {{"name": "data", "kind": "var", "type": "Var", "base": {{"Int": [0, 2]}}, "init": 0}}
                    ],
                    "functions": [
                        {{
                            "name": "writer",
                            "kind": "normal",
                            "body": [
                                {{"sid": "s1", "kind": "atomic_store", "resource": "flag", "value": "true", "ordering": "{store_ord}"}},
                                {{"sid": "s2", "kind": "return"}}
                            ]
                        }},
                        {{
                            "name": "reader",
                            "kind": "normal",
                            "locals": [{{"name": "f", "type": "Bool", "init": false}}],
                            "body": [
                                {{"sid": "s1", "kind": "atomic_load", "resource": "flag", "dst": "f", "ordering": "{load_ord}"}},
                                {{"sid": "s2", "kind": "return"}}
                            ]
                        }},
                        {{
                            "name": "main",
                            "kind": "normal",
                            "body": [
                                {{"sid": "s1", "kind": "spawn", "func": "writer", "handle": "h1"}},
                                {{"sid": "s2", "kind": "spawn", "func": "reader", "handle": "h2"}},
                                {{"sid": "s3", "kind": "join", "handle": "h1"}},
                                {{"sid": "s4", "kind": "join", "handle": "h2"}},
                                {{"sid": "s5", "kind": "return"}}
                            ]
                        }}
                    ]
                }}]
            }}"#
            );
            serde_json::from_str(&json).unwrap()
        };
        let contract: ContractSpec = serde_json::from_str(
            r#"{
            "name": "ord_health",
            "properties": [
                {"id": "health", "kind": "health", "checks": ["deadlock", "weak_ordering_hazard"]}
            ]
        }"#,
        )
        .unwrap();

        let bad = verify_program(
            &make_prog("Relaxed", "Relaxed"),
            &contract,
            EngineKind::Petri,
        );
        assert_eq!(bad.outcome, Outcome::Fail);
        assert!(
            bad.diagnostics
                .iter()
                .any(|d| d.message.contains("Relaxed"))
        );

        let good = verify_program(
            &make_prog("Release", "Acquire"),
            &contract,
            EngineKind::Petri,
        );
        assert_eq!(good.outcome, Outcome::Pass, "{:?}", good.diagnostics);
    }

    #[test]
    fn barrier_pass_deadlock_and_reusable_two_phase() {
        let make_barrier_prog = |parties: usize, two_phase: bool| -> sync_ir::ast::Program {
            let worker_body = if two_phase {
                r#"[
                    {"sid": "s1", "kind": "barrier_wait", "resource": "bar"},
                    {"sid": "s2", "kind": "barrier_wait", "resource": "bar"},
                    {"sid": "s3", "kind": "return"}
                ]"#
            } else {
                r#"[
                    {"sid": "s1", "kind": "barrier_wait", "resource": "bar"},
                    {"sid": "s2", "kind": "return"}
                ]"#
            };
            let json = format!(
                r#"{{
                "program": "barrier_test",
                "version": "4.0.0",
                "entry": "main::main",
                "modules": [{{
                    "name": "main",
                    "resources": [
                        {{"name": "bar", "kind": "sync", "type": "Barrier", "mode": "Sync", "count": {parties}}}
                    ],
                    "functions": [
                        {{"name": "w1", "kind": "normal", "body": {worker_body}}},
                        {{"name": "w2", "kind": "normal", "body": {worker_body}}},
                        {{"name": "main", "kind": "normal", "body": [
                            {{"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"}},
                            {{"sid": "s2", "kind": "spawn", "func": "w2", "handle": "h2"}},
                            {{"sid": "s3", "kind": "join", "handle": "h1"}},
                            {{"sid": "s4", "kind": "join", "handle": "h2"}},
                            {{"sid": "s5", "kind": "return"}}
                        ]}}
                    ]
                }}]
            }}"#
            );
            serde_json::from_str(&json).unwrap()
        };
        let contract: ContractSpec = serde_json::from_str(
            r#"{
            "name": "barrier_check",
            "properties": [
                {"id": "dl", "kind": "deadlock_free"},
                {"id": "health", "kind": "health", "checks": ["partial_deadlock", "double_lock", "resource_leak"]}
            ]
        }"#,
        )
        .unwrap();

        let pass = verify_program(&make_barrier_prog(2, false), &contract, EngineKind::Petri);
        assert_eq!(pass.outcome, Outcome::Pass, "{:?}", pass.diagnostics);
        assert!(pass.complete);

        let dl = verify_program(&make_barrier_prog(3, false), &contract, EngineKind::Petri);
        assert_eq!(dl.outcome, Outcome::Fail, "{:?}", dl.diagnostics);
        assert!(dl.complete);

        let two_phase = verify_program(&make_barrier_prog(2, true), &contract, EngineKind::Petri);
        assert_eq!(two_phase.outcome, Outcome::Pass, "{:?}", two_phase.diagnostics);
        assert!(two_phase.complete);
    }
}

/// The trusted model API above assumes complete input. Reject incomplete MIR
/// evidence before reaching it, even for existential properties.
pub fn verify_sync(
    ir: &sync_ir::sync::SyncIR,
    contract: &ContractSpec,
    por: bool,
) -> VerificationReport {
    let facts = &ir.facts;
    let mut violations = Vec::new();
    for hit in &facts.lock_across_await {
        violations.push(PropertyResult::simple(
            "NoLockAcrossAwait",
            Outcome::Fail,
            serde_json::to_string(hit).unwrap(),
        ));
    }
    for hit in &facts.toctou_splits {
        violations.push(PropertyResult::simple(
            "NoToctouSplit",
            Outcome::Fail,
            serde_json::to_string(hit).unwrap(),
        ));
    }
    for hit in facts.o1_purity.iter().filter(|p| !p.pure) {
        violations.push(PropertyResult::simple(
            "O1",
            Outcome::Fail,
            serde_json::to_string(hit).unwrap(),
        ));
    }
    for hit in &facts.o3_data_guards {
        if hit
            .required_lock
            .as_ref()
            .is_some_and(|r| !hit.definitely_held_locks.contains(r))
        {
            violations.push(PropertyResult::simple(
                "O3",
                Outcome::Fail,
                serde_json::to_string(hit).unwrap(),
            ));
        }
    }
    if !violations.is_empty()
        && facts.soundness_boundary.alias_complete
        && facts.soundness_boundary.unsafe_free
    {
        let mut r = VerificationReport::synthetic(Outcome::Fail, false);
        r.properties = violations;
        return r;
    }
    if !ir.facts.soundness_boundary.complete() {
        let mut report = VerificationReport::synthetic(Outcome::Unknown, false);
        report.por_requested = por;
        report.por_effective = false;
        report.por_disabled_reason = Some("incomplete_soundness_boundary".into());
        return report;
    }
    let mut report = verify_program_with_por(&ir.program, contract, EngineKind::Petri, por);
    enrich_report_timelines(&mut report, &ir.locations, None);
    report
}
