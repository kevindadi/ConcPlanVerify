//! End-to-end, LLM-free repair demonstration and rejection tests.

use protocol_engine::contract::ContractSpec;
use protocol_engine::model_check::{EngineKind, verify_program};
use protocol_engine::repair::candidates::{FileCandidateProvider, LockOrderEnumerator};
use protocol_engine::repair::{RepairOutcome, run_repair};
use protocol_engine::sem::outcome::Outcome;
use sync_ir::ast::Program;
use sync_ir::validate;

const BUGGY: &str = include_str!("fixtures/abba.json");

const CONTRACT: &str = include_str!("fixtures/deadlock.json");

fn parse(src: &str) -> Program {
    serde_json::from_str(src).unwrap()
}

fn spec(src: &str) -> ContractSpec {
    serde_json::from_str(src).unwrap()
}

#[test]
fn buggy_program_is_statically_valid_but_deadlocks() {
    let p = parse(BUGGY);
    assert!(
        validate::validate(&p).valid,
        "buggy program must be statically valid"
    );
    let report = verify_program(&p, &spec(CONTRACT), EngineKind::Petri);
    assert_eq!(report.outcome, Outcome::Fail);
    assert!(
        report
            .properties
            .iter()
            .any(|p| p.id == "no-deadlock" && p.outcome == Outcome::Fail)
    );
}

#[test]
fn end_to_end_lock_order_repair_succeeds() {
    let p = parse(BUGGY);
    let s = spec(CONTRACT);
    let mut provider = LockOrderEnumerator::new(&p, &s.allowed_scope);
    let report = run_repair(&p, &s, &mut provider, 8);
    assert_eq!(
        report.outcome,
        RepairOutcome::Repaired,
        "rounds: {:#?}",
        report.rounds
    );
    let accepted = report.accepted.as_ref().expect("accepted patch");
    assert!(accepted.function == "t1" || accepted.function == "t2");
    assert!(!accepted.changes.is_empty());
    let patched = report.accepted_program.as_ref().unwrap();
    assert!(validate::validate(patched).valid);
    let after = verify_program(patched, &s, EngineKind::Petri);
    assert_eq!(after.outcome, Outcome::Pass, "patched program must verify");
}

#[test]
fn rejects_patch_that_removes_required_behavior() {
    let p = parse(BUGGY);
    let s = spec(
        r#"{
      "name": "lockorder",
      "properties": [{"kind": "deadlock_free", "id": "no-deadlock"}],
      "preserved": [
        {"kind": "reachable", "description": "x reaches 2",
         "goal": {"kind": "var_eq", "resource": "x", "value": 2}}
      ],
      "allowed_scope": {"allow_statement_delete": true}
    }"#,
    );
    let patch_json = r#"[{
      "module": "main",
      "function": "t2",
      "id": "delete-required",
      "changes": [
        {"kind": "delete_statement", "sid": "s1"},
        {"kind": "delete_statement", "sid": "s3"},
        {"kind": "delete_statement", "sid": "s5"}
      ]
    }]"#;
    let mut provider = FileCandidateProvider::from_json(patch_json).unwrap();
    let report = run_repair(&p, &s, &mut provider, 4);
    assert_ne!(report.outcome, RepairOutcome::Repaired);
    assert!(report.rounds.iter().any(|r| !r.accepted));
}

#[test]
fn budget_exhaustion_when_no_candidate_satisfies() {
    let p = parse(BUGGY);
    let s = spec(
        r#"{
      "name": "lockorder",
      "properties": [{"kind": "deadlock_free", "id": "no-deadlock"}],
      "preserved": [
        {"kind": "reachable", "description": "impossible",
         "goal": {"kind": "false"}}
      ],
      "allowed_scope": {"allow_lock_reorder": true}
    }"#,
    );
    let mut provider = LockOrderEnumerator::new(&p, &s.allowed_scope);
    let report = run_repair(&p, &s, &mut provider, 1);
    assert_eq!(report.outcome, RepairOutcome::BudgetExhausted);
    assert!(report.rounds.iter().all(|r| !r.accepted));
}
#[test]
fn same_worker_twice() {
    let p = parse(&BUGGY.replace("[\"t1\", \"t2\"]", "[\"t1\", \"t1\"]"));
    let contract = spec(
        r#"{"name":"workers","properties":[{"kind":"deadlock_free","id":"dl"},{"kind":"reachability","id":"twice","goal":{"kind":"var_eq","resource":"main::x","value":2}}]}"#,
    );
    let r = verify_program(&p, &contract, EngineKind::Petri);
    assert_eq!(r.outcome, Outcome::Pass, "{r:?}");
}

#[test]
fn frontier_is_not_a_terminal() {
    let goal = serde_json::json!({"kind":"function_completed","function":"main::t1"});
    for prop in [
        serde_json::json!({"kind":"always_reachable","goal":goal}),
        serde_json::json!({"kind":"ctl","formula":{"op":"ef","arg":{"op":"atom","atom":goal}}}),
        serde_json::json!({"kind":"ltl","formula":{"op":"next","arg":{"op":"atom","atom":goal}}}),
        serde_json::json!({"kind":"before_completion","function":"main::main","witness":goal}),
    ] {
        let mut prop = prop;
        prop["id"] = "p".into();
        let mut c = spec(&serde_json::json!({"name":"bounded","properties":[prop]}).to_string());
        c.bounds.max_states = 1;
        let r = verify_program(&parse(BUGGY), &c, EngineKind::Petri);
        assert!(!r.complete);
        assert_eq!(r.outcome, Outcome::Unknown, "{r:?}");
        assert!(!r.por_effective);
    }
}
#[test]
fn refinement_requires_complete_graphs() {
    use protocol_engine::{refinement::sync::compare, sem::outcome::AnalysisBounds};
    use sync_ir::sync::*;
    let mut ir = SyncIR {
        schema: Schema::V1,
        program: parse(BUGGY),
        facts: MirFacts::default(),
        sections: vec![],
        initializations: vec![],
        locations: Default::default(),
    };
    let b = AnalysisBounds::default();
    assert_eq!(compare(&ir, &ir, &b), Err(Outcome::Unknown));
    ir.facts.soundness_boundary = SoundnessBoundary {
        unsafe_free: true,
        alias_complete: true,
        color_complete: true,
        unmodeled_ops: vec![],
    };
    assert!(compare(&ir, &ir, &b).unwrap().simulated);
    assert_eq!(
        compare(&ir, &ir, &AnalysisBounds { max_states: 1, ..b }),
        Err(Outcome::Unknown)
    );
}

#[test]
fn two_workers_cannot_complete_three_increments() {
    let p = parse(&BUGGY.replace("[\"t1\", \"t2\"]", "[\"t1\", \"t1\"]"));
    let contract = spec(
        r#"{"name":"workers","properties":[{"kind":"reachability","id":"three","goal":{"kind":"var_eq","resource":"main::x","value":3}}]}"#,
    );
    let r = verify_program(&p, &contract, EngineKind::Petri);
    assert!(r.complete);
    assert_eq!(r.outcome, Outcome::Fail, "{r:?}");
}
