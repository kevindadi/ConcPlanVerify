//! Differential tests (Interpreter vs Petri Engine, POR on vs off) and
//! bounded-truncation / branching-vs-linear temporal semantics tests (R1 Section 2).

use concir_ir::ast::Program;
use concir_sem::outcome::Outcome;
use concir_verify::contract::ContractSpec;
use concir_verify::model_check::{verify_program_with_por, EngineKind};

fn parse_prog(src: &str) -> Program {
    serde_json::from_str(src).expect("valid ConcIR program JSON")
}

fn parse_contract(src: &str) -> ContractSpec {
    serde_json::from_str(src).expect("valid contract JSON")
}

const PROGRESS_AND_TRAP_PROG: &str = r#"{
    "program": "ag_ef_bounded_test",
    "version": "4.0.0",
    "entry": "main::main",
    "modules": [{
        "name": "main",
        "resources": [
            {"name": "m", "kind": "sync", "type": "Mutex", "mode": "Sync"},
            {"name": "step", "kind": "var", "type": "Var", "base": {"Int": [0, 8]}, "init": 0},
            {"name": "goal", "kind": "var", "type": "Var", "base": "Bool", "init": false},
            {"name": "dead", "kind": "var", "type": "Var", "base": "Bool", "init": false}
        ],
        "protection": [
            {"var": "step", "lock": "m"},
            {"var": "goal", "lock": "m"},
            {"var": "dead", "lock": "m"}
        ],
        "functions": [
            {
                "name": "worker",
                "kind": "normal",
                "body": [
                    {"sid": "s1", "kind": "mutex_lock", "resource": "m"},
                    {"sid": "s2", "kind": "write_shared", "resource": "step", "expr": "step + 1"},
                    {"sid": "s3", "kind": "write_shared", "resource": "step", "expr": "step + 1"},
                    {"sid": "s4", "kind": "write_shared", "resource": "step", "expr": "step + 1"},
                    {"sid": "s5", "kind": "write_shared", "resource": "goal", "expr": "true"},
                    {"sid": "s6", "kind": "mutex_unlock", "resource": "m"},
                    {"sid": "s7", "kind": "return"}
                ]
            },
            {
                "name": "main",
                "kind": "normal",
                "body": [
                    {"sid": "s1", "kind": "spawn", "func": "worker", "handle": "h1"},
                    {"sid": "s2", "kind": "join", "handle": "h1"},
                    {"sid": "s3", "kind": "return"}
                ]
            }
        ]
    }]
}"#;

#[test]
fn truncated_ag_ef_returns_unknown_never_false_fail_or_pass() {
    let prog = parse_prog(PROGRESS_AND_TRAP_PROG);
    // Goal `goal == true` is reachable at depth > 2, so `max_states = 3` truncates
    // before any goal state is seen. Outcome MUST be Unknown (never false Fail or Pass).
    let truncated_spec = parse_contract(
        r#"{
            "name": "ag_ef_truncated",
            "properties": [
                {"id": "ag_ef_goal", "kind": "always_reachable", "goal": {"kind": "var_eq", "resource": "main::goal", "value": true}}
            ],
            "bounds": {"max_states": 3}
        }"#,
    );
    for engine in [EngineKind::Interpreter, EngineKind::Petri] {
        let rep = verify_program_with_por(&prog, &truncated_spec, engine, true);
        assert!(!rep.complete);
        assert!(rep.truncated);
        assert!(rep.frontier_state_count > 0);
        assert_eq!(rep.outcome, Outcome::Unknown, "engine={engine:?} rep={rep:?}");
        assert_eq!(rep.properties[0].outcome, Outcome::Unknown);
        // Branching-time AG EF conservatively disables POR and records reason.
        assert!(!rep.por_effective);
        assert_eq!(
            rep.por_disabled_reason.as_deref(),
            Some("branching_time_ctl_or_ag_ef_property")
        );
    }

    // With sufficient bounds, AG EF passes cleanly on both engines.
    let full_spec = parse_contract(
        r#"{
            "name": "ag_ef_full",
            "properties": [
                {"id": "ag_ef_goal", "kind": "always_reachable", "goal": {"kind": "var_eq", "resource": "main::goal", "value": true}}
            ],
            "bounds": {"max_states": 256}
        }"#,
    );
    let r_interp = verify_program_with_por(&prog, &full_spec, EngineKind::Interpreter, true);
    let r_petri = verify_program_with_por(&prog, &full_spec, EngineKind::Petri, true);
    assert_eq!(r_interp.outcome, Outcome::Pass);
    assert_eq!(r_petri.outcome, Outcome::Pass);
}

#[test]
fn truncated_graph_with_closed_dead_end_proves_ag_ef_fail() {
    // Fast trap vs slow goal: if `w1` writes `x = 1` before `w2` checks `x == 0`,
    // `w2` skips setting `goal = true` and both reach a closed terminal state at depth ~6.
    // Meanwhile the branch where `w2` sees `x == 0` first takes many steps, truncating at `max_states = 24`.
    let prog = parse_prog(
        r#"{
            "program": "closed_trap_test",
            "version": "4.0.0",
            "entry": "main::main",
            "modules": [{
                "name": "main",
                "resources": [
                    {"name": "x", "kind": "var", "type": "Var", "base": {"Int": [0, 2]}, "init": 0},
                    {"name": "step", "kind": "var", "type": "Var", "base": {"Int": [0, 10]}, "init": 0},
                    {"name": "goal", "kind": "var", "type": "Var", "base": "Bool", "init": false}
                ],
                "functions": [
                    {
                        "name": "w1",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "write_shared", "resource": "x", "expr": "1"},
                            {"sid": "s2", "kind": "return"}
                        ]
                    },
                    {
                        "name": "w2",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "branch", "cond": "x == 0", "then": "s2", "else": "s11"},
                            {"sid": "s2", "kind": "write_shared", "resource": "step", "expr": "1"},
                            {"sid": "s3", "kind": "write_shared", "resource": "step", "expr": "2"},
                            {"sid": "s4", "kind": "write_shared", "resource": "step", "expr": "3"},
                            {"sid": "s5", "kind": "write_shared", "resource": "step", "expr": "4"},
                            {"sid": "s6", "kind": "write_shared", "resource": "step", "expr": "5"},
                            {"sid": "s7", "kind": "write_shared", "resource": "step", "expr": "6"},
                            {"sid": "s8", "kind": "write_shared", "resource": "step", "expr": "7"},
                            {"sid": "s9", "kind": "write_shared", "resource": "step", "expr": "8"},
                            {"sid": "s10", "kind": "write_shared", "resource": "goal", "expr": "true"},
                            {"sid": "s11", "kind": "return"}
                        ]
                    },
                    {
                        "name": "main",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"},
                            {"sid": "s2", "kind": "spawn", "func": "w2", "handle": "h2"},
                            {"sid": "s3", "kind": "join", "handle": "h1"},
                            {"sid": "s4", "kind": "join", "handle": "h2"},
                            {"sid": "s5", "kind": "return"}
                        ]
                    }
                ]
            }]
        }"#,
    );
    let spec = parse_contract(
        r#"{
            "name": "closed_trap",
            "properties": [
                {"id": "ag_ef_goal", "kind": "always_reachable", "goal": {"kind": "var_eq", "resource": "main::goal", "value": true}}
            ],
            "bounds": {"max_depth": 11}
        }"#,
    );
    let rep_i = verify_program_with_por(&prog, &spec, EngineKind::Interpreter, true);
    let rep_p = verify_program_with_por(&prog, &spec, EngineKind::Petri, true);
    assert_eq!(rep_i.outcome, Outcome::Fail, "interp: {rep_i:?}");
    assert_eq!(rep_p.outcome, Outcome::Fail, "petri: {rep_p:?}");
}

#[test]
fn differential_interp_vs_petri_and_por_on_vs_off_agree() {
    let abba_buggy: Program = serde_json::from_str(include_str!("../../../tests/repro_bench/already_correct.json"))
        .expect("already_correct.json");
    let safety_contract = parse_contract(
        r#"{
            "name": "diff_safety",
            "properties": [
                {"id": "dl", "kind": "deadlock_free"},
                {"id": "health", "kind": "health", "checks": ["deadlock", "data_race", "resource_leak"]}
            ]
        }"#,
    );
    let i_por = verify_program_with_por(&abba_buggy, &safety_contract, EngineKind::Interpreter, true);
    let i_nopor = verify_program_with_por(&abba_buggy, &safety_contract, EngineKind::Interpreter, false);
    let p_por = verify_program_with_por(&abba_buggy, &safety_contract, EngineKind::Petri, true);
    let p_nopor = verify_program_with_por(&abba_buggy, &safety_contract, EngineKind::Petri, false);

    assert_eq!(i_por.outcome, Outcome::Pass);
    assert_eq!(i_por.outcome, i_nopor.outcome);
    assert_eq!(p_por.outcome, p_nopor.outcome);
    assert_eq!(i_por.outcome, p_por.outcome);
    assert!(!i_nopor.por_effective);
    assert_eq!(
        i_nopor.por_disabled_reason.as_deref(),
        Some("disabled_by_caller (--no-por)")
    );
}
