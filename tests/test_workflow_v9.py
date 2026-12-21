"""Comprehensive offline + live-backend tests for PR #2 Dual-Track FSM Workflow & ConcVerifyEngine."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from concplan.__main__ import main as cli_main
from concplan.core.client import ConcirClient
from concplan.core.engine import ConcVerifyEngine, EngineResult, Verdict
from concplan.core.providers import ScriptedProvider
from concplan.core.toolchain import find_concverify, find_concverify_mir
from concplan.workflow import (
    AntiOscillationGuard,
    BudgetGuard,
    DiagnosticRouter,
    MonotonicBestCheckpoint,
    RequirementPreservationGuard,
    RunLedger,
    WorkflowState,
    resume_workflow,
    run_code_first_workflow,
    run_plan_workflow,
)


def _has_smt_solver() -> bool:
    return bool(shutil.which("z3") or shutil.which("cvc5"))


class DiagnosticRouterAll12ClassesTests(unittest.TestCase):
    """Verify DiagnosticRouter classifies all 12 failure classes with exact next_action and feedback."""

    def test_1_schema_invalid(self):
        res = EngineResult.from_payload(
            command="validate-contract",
            payload={
                "verdict": "FAIL",
                "complete": True,
                "validation": {
                    "ok": False,
                    "issues": [{"severity": "error", "code": "invalid_bounds_range", "message": "min > max"}],
                },
            },
            exit_code=1,
        )
        d = DiagnosticRouter.classify(res)
        self.assertEqual(d.category, "schema_invalid")
        self.assertEqual(d.next_action, "local_schema_fix")
        self.assertIn("invalid_bounds_range", json.dumps(d.as_dict()))

    def test_2_compile_error_two_pass_attribution(self):
        rustc = (
            "error[E0277]: the trait bound `domain::Receipt: Clone` is not satisfied\n"
            "  --> src/domain.rs:48:12\n"
            "   |\n"
            "48 | const _: fn() = || { assert_domain_bounds::<Receipt>(); };\n"
        )
        hole_ctx = {
            "type_hole_meta": {"th1": {"id": "th1", "type_name": "Receipt", "file": "src/domain.rs", "start_line": 5}},
            "type_hole_ranges": {"th1": {"file": "src/domain.rs", "start_line": 5, "end_line": 12}},
        }
        res = EngineResult.from_payload(command="extract-mir", payload={"verdict": "ERROR", "complete": False}, exit_code=2)
        d = DiagnosticRouter.classify(res, rustc_output=rustc, hole_context=hole_ctx)
        self.assertEqual(d.category, "compile_error")
        self.assertEqual(d.next_action, "local_code_patch")
        self.assertEqual(d.offending_holes, ["th1"])
        self.assertIn("th1", d.to_prompt_feedback())

    def test_3_lock_order_deadlock(self):
        res = EngineResult.from_payload(
            command="explore",
            payload={
                "verdict": "FAIL",
                "complete": True,
                "protocol": {
                    "outcome": "FAIL",
                    "complete": True,
                    "properties": [{"id": "dl", "kind": "deadlock_free", "outcome": "FAIL"}],
                    "diagnostics": [{"triage_category": "lock_order_deadlock", "message": "ABBA cycle"}],
                },
            },
            exit_code=1,
        )
        d = DiagnosticRouter.classify(res)
        self.assertEqual(d.category, "lock_order_deadlock")
        self.assertEqual(d.next_action, "deterministic_repair")

    def test_4_o1_purity(self):
        res = EngineResult.from_payload(
            command="verify-refinement",
            payload={
                "verdict": "FAIL",
                "complete": False,
                "facts": {
                    "o1_purity": [
                        {
                            "hole_id": "h1",
                            "pure": False,
                            "chain": ["w1", "helper", "std::sync::Mutex::lock"],
                            "span": {"file": "src/main.rs", "line": 14, "col": 5},
                        }
                    ]
                },
            },
            exit_code=1,
        )
        d = DiagnosticRouter.classify(res)
        self.assertEqual(d.category, "o1_purity")
        self.assertEqual(d.next_action, "local_hole_patch")
        self.assertEqual(d.offending_holes, ["h1"])
        self.assertIn("src/main.rs:14:5", d.spans)

    def test_5_o3_data_guard(self):
        res = EngineResult.from_payload(
            command="analyze-crate",
            payload={
                "verdict": "FAIL",
                "complete": False,
                "facts": {
                    "o3_data_guards": [
                        {
                            "field": "balance",
                            "access_kind": "Write",
                            "required_lock": "lock_acct",
                            "definitely_held_locks": [],
                            "span": {"file": "src/main.rs", "line": 22, "col": 9},
                        }
                    ]
                },
            },
            exit_code=1,
        )
        d = DiagnosticRouter.classify(res)
        self.assertEqual(d.category, "o3_data_guard")
        self.assertEqual(d.next_action, "local_code_patch")
        fb = d.to_prompt_feedback()
        self.assertIn("balance", fb)
        self.assertIn("lock_acct", fb)
        self.assertIn("src/main.rs:22:9", fb)

    def test_6_lock_across_await(self):
        res = EngineResult.from_payload(
            command="analyze-crate",
            payload={
                "verdict": "FAIL",
                "complete": True,
                "facts": {
                    "lock_across_await": [
                        {
                            "fn_name": "worker",
                            "yield_span": {"file": "src/main.rs", "line": 7, "col": 13},
                            "held_guard_type": "MutexGuard<'_, State>",
                            "resource": "saved0",
                        }
                    ]
                },
            },
            exit_code=1,
        )
        d = DiagnosticRouter.classify(res)
        self.assertEqual(d.category, "lock_across_await")
        self.assertEqual(d.next_action, "local_code_patch")
        fb = d.to_prompt_feedback()
        self.assertIn("worker", fb)
        self.assertIn("MutexGuard<'_, State>", fb)
        self.assertIn("src/main.rs:7:13", fb)

    def test_7_toctou_split(self):
        res = EngineResult.from_payload(
            command="analyze-crate",
            payload={
                "verdict": "FAIL",
                "complete": True,
                "facts": {
                    "toctou_splits": [
                        {
                            "fn_name": "withdraw",
                            "resource": "m",
                            "read_span": {"file": "src/main.rs", "line": 3, "col": 5},
                            "drop_span": {"file": "src/main.rs", "line": 4, "col": 5},
                            "reacquire_span": {"file": "src/main.rs", "line": 5, "col": 5},
                            "write_span": {"file": "src/main.rs", "line": 5, "col": 12},
                            "carried_var": "_3",
                        }
                    ]
                },
            },
            exit_code=1,
        )
        d = DiagnosticRouter.classify(res)
        self.assertEqual(d.category, "toctou_split")
        self.assertEqual(d.next_action, "local_code_patch")
        fb = d.to_prompt_feedback()
        self.assertIn("_3", fb)
        self.assertIn("src/main.rs:3:5", fb)
        self.assertIn("src/main.rs:5:12", fb)

    def test_8_domain_invariant_fail_unwind_and_init(self):
        for exit_kind, model in (
            ("UnwindExit", {"a": "1", "b": "18446744073709551615", "amt": "1"}),
            ("Init", {"active": "10", "cap": "5"}),
            ("EarlyReturnErr", {"a": "10", "b": "5", "amt": "3"}),
        ):
            res = EngineResult.from_payload(
                command="verify-domain",
                payload={
                    "verdict": "FAIL",
                    "complete": True,
                    "domain": [
                        {
                            "function": "transfer",
                            "id": "inv_1",
                            "verdict": "FAIL",
                            "complete": True,
                            "exit": exit_kind,
                            "span": {"file": "src/main.rs", "line": 12, "col": 5},
                            "model": model,
                            "query": "/tmp/q/vc-1.smt2",
                        }
                    ],
                },
                exit_code=1,
            )
            d = DiagnosticRouter.classify(res)
            self.assertEqual(d.category, "domain_invariant_fail")
            self.assertEqual(d.next_action, "local_code_patch")
            fb = d.to_prompt_feedback(max_chars=1200)
            self.assertIn(exit_kind, fb)
            self.assertIn("vc-1.smt2", fb)
            self.assertLessEqual(len(fb), 1200)

    def test_9_protocol_or_refinement_fail_missing_anchor_vs_structural(self):
        res_anchor = EngineResult.from_payload(
            command="verify-refinement",
            payload={
                "verdict": "FAIL",
                "complete": False,
                "facts": {
                    "soundness_boundary": {
                        "unsafe_free": True,
                        "alias_complete": True,
                        "color_complete": True,
                        "unmodeled_ops": [
                            {
                                "reason": "unresolved_anchor_protocol:fn_main_w1",
                                "span": {"file": "src/main.rs", "line": 30, "col": 1},
                            }
                        ],
                    }
                },
            },
            exit_code=1,
        )
        d_anchor = DiagnosticRouter.classify(res_anchor)
        self.assertEqual(d_anchor.category, "protocol_or_refinement_fail")
        self.assertEqual(d_anchor.next_action, "local_hole_patch")
        self.assertEqual(d_anchor.offending_holes, ["fn_main_w1"])

        res_struct = EngineResult.from_payload(
            command="verify-refinement",
            payload={
                "verdict": "FAIL",
                "complete": True,
                "simulation": {
                    "simulated": False,
                    "lock_divergences": ["lock_b before lock_a"],
                    "deadlocked_impl_states": [],
                    "spec_has_deadlock": False,
                },
            },
            exit_code=1,
        )
        d_struct = DiagnosticRouter.classify(res_struct)
        self.assertEqual(d_struct.category, "protocol_or_refinement_fail")
        self.assertEqual(d_struct.next_action, "escalate_to_plan")

    def test_10_soundness_boundary_incomplete(self):
        res = EngineResult.from_payload(
            command="analyze-crate",
            payload={
                "verdict": "UNKNOWN",
                "complete": False,
                "facts": {
                    "soundness_boundary": {
                        "unsafe_free": False,
                        "alias_complete": False,
                        "color_complete": True,
                        "unmodeled_ops": [
                            {"reason": "dynamic_atomic_initializer", "span": {"file": "src/main.rs", "line": 4, "col": 5}}
                        ],
                    }
                },
            },
            exit_code=3,
        )
        d = DiagnosticRouter.classify(res)
        self.assertEqual(d.category, "soundness_boundary_incomplete")
        self.assertEqual(d.next_action, "boundary_refactor")
        self.assertNotEqual(d.verdict, "PASS")
        self.assertIn("unsafe_free", d.to_prompt_feedback())

    def test_11_state_space_truncated_bounded_backoff(self):
        res = EngineResult.from_payload(
            command="explore",
            payload={
                "verdict": "UNKNOWN",
                "complete": False,
                "protocol": {
                    "outcome": "UNKNOWN",
                    "complete": False,
                    "truncated": True,
                    "states_explored": 200000,
                    "frontier_state_count": 42,
                },
            },
            exit_code=3,
        )
        d1 = DiagnosticRouter.classify(res, bounds_increased=False)
        self.assertEqual(d1.category, "state_space_truncated")
        self.assertEqual(d1.next_action, "increase_bounds_once")
        d2 = DiagnosticRouter.classify(res, bounds_increased=True)
        self.assertEqual(d2.category, "state_space_truncated")
        self.assertEqual(d2.next_action, "halt_unresolved")

    def test_12_solver_unavailable_or_timeout(self):
        res = EngineResult.from_payload(
            command="verify-domain",
            payload={
                "verdict": "UNKNOWN",
                "complete": False,
                "domain": [
                    {
                        "function": "take",
                        "id": "pool_cap",
                        "verdict": "UNKNOWN",
                        "complete": False,
                        "reason": "solver_timeout",
                    }
                ],
            },
            exit_code=3,
        )
        d = DiagnosticRouter.classify(res, current_solver="z3")
        self.assertEqual(d.category, "solver_unavailable_or_timeout")
        self.assertEqual(d.next_action, "fallback_solver_or_halt")
        self.assertEqual(d.suggested_solver, "cvc5")

    def test_rich_counterexample_and_timeline_formatting(self):
        # 1. Domain invariant FAIL with evaluated pre/post summary & source_line
        dom_res = EngineResult.from_payload(
            command="analyze-crate",
            payload={
                "verdict": "FAIL",
                "complete": True,
                "domain": [
                    {
                        "function": "transfer",
                        "id": "sum_ok",
                        "verdict": "FAIL",
                        "complete": True,
                        "exit": "UnwindExit",
                        "span": {"file": "src/main.rs", "line": 8, "col": 9},
                        "model": {"a": "1", "b": "18446744073709551614", "amt": "1"},
                        "counterexample": {
                            "pre_values": {"a": "1", "b": "18446744073709551614", "amt": "1"},
                            "post_values": {"a": "0", "b": "18446744073709551614", "amt": "1"},
                            "pre_summary": "pre: a + b = 18446744073709551615",
                            "post_summary": "post(UnwindExit): a + b = 18446744073709551614 != 18446744073709551615",
                            "source_line": "self.b += amt;",
                        },
                    }
                ],
            },
            exit_code=1,
        )
        dd = DiagnosticRouter.classify(dom_res)
        self.assertEqual(dd.category, "domain_invariant_fail")
        dfb = dd.to_prompt_feedback()
        self.assertIn("pre: a + b = 18446744073709551615", dfb)
        self.assertIn("post(UnwindExit): a + b = 18446744073709551614 != 18446744073709551615", dfb)
        self.assertIn("self.b += amt;", dfb)
        self.assertIn('"a": "0"', dfb)

        # 2. Lock-order deadlock with source-mapped interleaving_timeline
        dl_res = EngineResult.from_payload(
            command="analyze-crate",
            payload={
                "verdict": "FAIL",
                "complete": True,
                "protocol": {
                    "outcome": "FAIL",
                    "complete": True,
                    "diagnostics": [
                        {
                            "triage_category": "lock_order_deadlock",
                            "message": "ABBA deadlock",
                            "interleaving_timeline": [
                                {
                                    "step": 1,
                                    "thread": 1,
                                    "role_fn": "main::transfer__a__b",
                                    "sid": "s2",
                                    "action": "mutex_lock(main::a, Statement)",
                                    "span": {"file": "src/main.rs", "line": 3, "col": 5},
                                    "source_line": "let _gx = x.lock().unwrap();",
                                    "held_locks_after": ["main::a"],
                                },
                                {
                                    "step": 2,
                                    "thread": 2,
                                    "role_fn": "main::transfer__b__a",
                                    "sid": "s2",
                                    "action": "mutex_lock(main::b, Statement)",
                                    "span": {"file": "src/main.rs", "line": 3, "col": 5},
                                    "source_line": "let _gx = x.lock().unwrap();",
                                    "held_locks_after": ["main::b"],
                                },
                            ],
                        }
                    ],
                },
            },
            exit_code=1,
        )
        ld = DiagnosticRouter.classify(dl_res)
        self.assertEqual(ld.category, "lock_order_deadlock")
        lfb = ld.to_prompt_feedback()
        self.assertIn("Interleaving Timeline:", lfb)
        self.assertIn("Step 1 [T1 main::transfer__a__b @ src/main.rs:3:5]", lfb)
        self.assertIn("holds=[main::a]", lfb)
        self.assertIn("let _gx = x.lock().unwrap();", lfb)


class GuardsAndLedgerTests(unittest.TestCase):
    """Verify AntiOscillationGuard, MonotonicBestCheckpoint, RequirementPreservationGuard, BudgetGuard, and RunLedger."""

    def test_anti_oscillation_detects_a_b_a_cycle(self):
        guard = AntiOscillationGuard()
        c1 = guard.check_and_record("hash_A", step_id=1)
        self.assertFalse(c1.oscillating)
        c2 = guard.check_and_record("hash_B", step_id=2)
        self.assertFalse(c2.oscillating)
        c3 = guard.check_and_record("hash_A", step_id=3)
        self.assertTrue(c3.oscillating)
        self.assertEqual(c3.previous_step, 1)
        self.assertEqual(c3.cycle_length, 2)
        self.assertIn("OSCILLATION DETECTED", c3.feedback or "")

    def test_monotonic_best_checkpoint_detects_regression(self):
        cp = MonotonicBestCheckpoint()
        u1 = cp.evaluate(
            MonotonicBestCheckpoint.compute_score(
                compiles=True,
                boundary_complete=True,
                zero_static_errors=True,
                protocol_pass_count=2,
                domain_pass_count=1,
            ),
            {"round": 1},
            passed_checks={"compiles", "proto:dl", "proto:health", "domain:cap:take:Normal"},
        )
        self.assertTrue(u1.improved)
        self.assertFalse(u1.regressed)

        # Patch breaks proto:health even though domain count stayed 1
        u2 = cp.evaluate(
            MonotonicBestCheckpoint.compute_score(
                compiles=True,
                boundary_complete=True,
                zero_static_errors=True,
                protocol_pass_count=1,
                domain_pass_count=1,
            ),
            {"round": 2},
            passed_checks={"compiles", "proto:dl", "domain:cap:take:Normal"},
        )
        self.assertFalse(u2.improved)
        self.assertTrue(u2.regressed)
        self.assertEqual(u2.regressed_checks, ["proto:health"])
        self.assertIn("proto:health", u2.regression_feedback or "")
        # Best score stays monotonically at round 1
        self.assertEqual(cp.best_score, (1, 1, 1, 2, 1))

    def test_requirement_preservation_lock_protects_domain_invariants(self):
        base = {
            "name": "pool",
            "properties": [{"kind": "deadlock_free", "id": "dl"}],
            "domain_invariants": [
                {
                    "kind": "bounds",
                    "id": "pool_cap",
                    "expr": {"Var": "active"},
                    "min": {"Int": 0},
                    "max": {"Var": "cap"},
                }
            ],
        }
        # Identical passes
        ok = RequirementPreservationGuard.check(base, base)
        self.assertTrue(ok.preserved, ok.reasons)

        # Dropping domain_invariants is rejected
        dropped = {"name": "pool", "properties": [{"kind": "deadlock_free", "id": "dl"}], "domain_invariants": []}
        chk_drop = RequirementPreservationGuard.check(base, dropped)
        self.assertFalse(chk_drop.preserved)
        self.assertTrue(chk_drop.diff.removed_domain_invariants)

        # Weakening bounds max is rejected
        weakened = {
            "name": "pool",
            "properties": [{"kind": "deadlock_free", "id": "dl"}],
            "domain_invariants": [
                {
                    "kind": "bounds",
                    "id": "pool_cap",
                    "expr": {"Var": "active"},
                    "min": {"Int": 0},
                    "max": {"Int": 999999},
                }
            ],
        }
        chk_weak = RequirementPreservationGuard.check(base, weakened)
        self.assertFalse(chk_weak.preserved)
        self.assertTrue(chk_weak.diff.modified_domain_invariants)

    def test_budget_guard_and_ledger_atomic_persistence_and_crash_tolerance(self):
        budget = BudgetGuard(max_stage_attempts={"patch": 2}, max_consecutive_errors=2)
        self.assertTrue(budget.check_stage("patch").allowed)
        budget.record("patch", wall_ms=10, tokens=100, had_error=True)
        budget.record("patch", wall_ms=10, tokens=100, had_error=True)
        self.assertFalse(budget.check_stage("patch").allowed)

        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "run1"
            ledger = RunLedger(run_dir, track="code_first", config={"solver": "auto"})
            ledger.record_transition(
                state=WorkflowState.ANALYZE_CRATE,
                input_hash="abc123",
                verdict="FAIL",
                diagnosis_category="domain_invariant_fail",
                next_action="local_code_patch",
                wall_ms=55,
                tokens=200,
            )
            # Simulate crash leaving truncated trailing line in run_ledger.jsonl
            with ledger.ledger_path.open("a", encoding="utf-8") as fh:
                fh.write('{"step_id": 2, "truncated')

            loaded = RunLedger.load(run_dir)
            self.assertEqual(loaded.checkpoint.step_id, 1)
            self.assertEqual(loaded.checkpoint.state, WorkflowState.ANALYZE_CRATE.value)
            self.assertEqual(loaded.checkpoint.total_wall_ms, 55)
            self.assertEqual(loaded.checkpoint.total_tokens, 200)
            self.assertEqual(len(loaded.entries), 1)


@unittest.skipUnless(
    find_concverify() and find_concverify_mir() and _has_smt_solver(),
    "Requires concverify, concverify-mir, and z3/cvc5",
)
class LiveDualTrackWorkflowTests(unittest.TestCase):
    """End-to-end offline tests using real concverify + concverify-mir + Z3."""

    def test_track_a_unwind_unsafe_transfer_repaired_to_pass_and_cli_analyze(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            crate = root / "transfer_crate"
            (crate / "src").mkdir(parents=True)
            (crate / "Cargo.toml").write_text(
                "[workspace]\n[package]\nname = 'transfer_probe'\nversion = '0.1.0'\nedition = '2024'\n",
                encoding="utf-8",
            )
            # Buggy: unchecked `g.a -= amt; g.b += amt;` panics on overflow in `g.b += amt`
            # AFTER debiting `g.a`, leaving a + b != pre(a) + pre(b) on UnwindExit!
            buggy_src = """use std::sync::Mutex;
struct Pair { a: u64, b: u64 }
fn transfer(m: &Mutex<Pair>, amt: u64) {
    let mut g = m.lock().unwrap();
    if g.a >= amt {
        g.a -= amt;
        g.b += amt;
    }
}
fn main() {
    let m = Mutex::new(Pair { a: 10, b: 20 });
    transfer(&m, 5);
}
"""
            fixed_src = """use std::sync::Mutex;
struct Pair { a: u64, b: u64 }
fn transfer(m: &Mutex<Pair>, amt: u64) -> Option<()> {
    let mut g = m.lock().unwrap();
    let next_a = g.a.checked_sub(amt)?;
    let next_b = g.b.checked_add(amt)?;
    g.a = next_a;
    g.b = next_b;
    Some(())
}
fn main() {
    let m = Mutex::new(Pair { a: 10, b: 20 });
    let _ = transfer(&m, 5);
}
"""
            (crate / "src/main.rs").write_text(buggy_src, encoding="utf-8")

            contract = {
                "name": "transfer_conservation",
                "domain_invariants": [
                    {
                        "kind": "conservation",
                        "id": "sum_conserved",
                        "scope": {"structs": ["Pair"]},
                        "expr_lhs": {"Bin": ["Add", {"Var": "a"}, {"Var": "b"}]},
                        "expr_rhs": {"Bin": ["Add", {"Pre": "a"}, {"Pre": "b"}]},
                    }
                ],
            }

            provider = ScriptedProvider([{"text": json.dumps({"files": {"src/main.rs": fixed_src}})}])
            wf_out = root / "track_a_run"
            res = run_code_first_workflow(
                crate,
                out_dir=wf_out,
                contract=contract,
                patch_provider=provider,
                solver="auto",
                require_init=True,
                max_rounds=3,
            )
            self.assertEqual(res.status, "verified", res.as_dict())
            self.assertEqual(res.verdict, Verdict.PASS.value)
            self.assertTrue(res.complete)
            self.assertEqual(res.rounds, 2)
            # Round 1 must have caught UnwindExit with a concrete Z3 model
            r1 = res.history[0]
            self.assertEqual(r1["verdict"], "FAIL")
            self.assertEqual(r1["diagnosis"]["category"], "domain_invariant_fail")
            self.assertTrue(
                any(cx["exit"] == "UnwindExit" and cx["model"] for cx in r1["diagnosis"]["counterexamples"]),
                r1["diagnosis"],
            )
            # Prompt sent to patch_provider must contain UnwindExit guidance
            self.assertEqual(len(provider.calls), 1)
            self.assertIn("UnwindExit", provider.calls[0].requirements)
            # Persisted ledger & atomic state.json
            self.assertTrue(Path(res.ledger_path).is_file())
            self.assertTrue(Path(res.state_path).is_file())
            loaded = RunLedger.load(wf_out)
            self.assertEqual(loaded.checkpoint.state, WorkflowState.VERIFIED.value)

            # Verify CLI `concplan analyze` on the repaired crate
            cpath = root / "c.json"
            cpath.write_text(json.dumps(contract), encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main([
                    "--out", str(root / "cli_analyze"),
                    "analyze", str(res.crate_dir),
                    "--contract", str(cpath),
                    "--require-init",
                ])
            self.assertEqual(rc, 0, buf.getvalue())
            cli_payload = json.loads(buf.getvalue())
            self.assertEqual(cli_payload["status"], "verified")

    def test_track_b_plan_pause_resume_and_unified_mir_domain_smt_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            intent_payload = {
                "title": "Bounded Lease Pool",
                "summary": "Two worker roles acquire a Mutex-guarded lease pool while preserving 0 <= active <= cap.",
                "goals": [
                    {"id": "G1", "category": "safety", "verifiable": True, "description": "No deadlock across workers."},
                    {"id": "G2", "category": "liveness", "verifiable": True, "description": "Workers w1 and w2 complete."},
                ],
                "assumptions": [
                    {
                        "id": "A1",
                        "dimension": "topology",
                        "assumption": "2 concurrent workers (w1, w2)",
                        "rationale": "Minimal interleaving",
                        "override_hint": "Increase worker count",
                        "kind": "design_choice",
                    }
                ],
                "scope": {
                    "verified_concurrency": ["Mutex pool lock ordering and deadlock freedom"],
                    "deferred_sequential": [{"name": "LeaseTag", "kind": "TypeHole", "description": "Pure lease tag struct"}],
                },
                "entities": {
                    "roles": ["w1", "w2"],
                    "resources": [
                        {"name": "pool", "kind": "Mutex", "domain": "()"},
                        {"name": "active", "kind": "Var", "domain": "Int[0..=5]", "init": 0},
                        {"name": "cap", "kind": "Var", "domain": "Int[0..=5]", "init": 5},
                    ],
                    "domain_types": [
                        {"name": "LeaseTag", "kind": "hole", "description": "Pure lease metadata struct"}
                    ],
                },
                "subtasks": [
                    {
                        "id": "T1",
                        "name": "domain_types",
                        "kind": "domain_types",
                        "title": "LeaseTag Domain Struct",
                        "target_types": ["LeaseTag"],
                        "intra_task_logic": "Define Copy/Clone/Default LeaseTag.",
                        "inter_task_protocol": "Zero locks.",
                        "goals": ["G1"],
                    },
                    {
                        "id": "T2",
                        "name": "w1",
                        "kind": "concurrent_role",
                        "title": "Worker w1",
                        "target_functions": ["main::w1"],
                        "reads_resources": ["active", "cap"],
                        "writes_resources": ["active"],
                        "intra_task_logic": "Increment active only when active < cap.",
                        "inter_task_protocol": "Hold pool mutex.",
                        "goals": ["G1", "G2"],
                    },
                    {
                        "id": "T3",
                        "name": "w2",
                        "kind": "concurrent_role",
                        "title": "Worker w2",
                        "target_functions": ["main::w2"],
                        "reads_resources": ["active", "cap"],
                        "writes_resources": ["active"],
                        "intra_task_logic": "Increment active only when active < cap.",
                        "inter_task_protocol": "Hold pool mutex.",
                        "goals": ["G1", "G2"],
                    },
                ],
                "contract": {
                    "name": "lease_pool_contract",
                    "properties": [
                        {"kind": "deadlock_free", "id": "dl", "req": ["G1"]},
                    ],
                    "domain_invariants": [
                        {
                            "kind": "bounds",
                            "id": "pool_bounds",
                            "expr": {"Var": "active"},
                            "min": {"Int": 0},
                            "max": {"Var": "cap"},
                        }
                    ],
                },
            }

            scir_payload = {
                "program": "lease_pool",
                "version": "5.0.0",
                "entry": "main::main",
                "modules": [
                    {
                        "name": "main",
                        "req": ["G1", "G2"],
                        "provides": {"resources": ["pool", "active", "cap"], "functions": ["main", "w1", "w2"]},
                        "requires": {"resources": [], "functions": []},
                        "types": [
                            {"name": "LeaseTag", "ty": {"Hole": {"description": "Pure lease tag", "req": ["G1"]}}}
                        ],
                        "resources": [
                            {"name": "pool", "kind": "sync", "type": "Mutex", "mode": "Sync", "req": ["G1"]},
                            {"name": "active", "kind": "var", "type": "Var", "base": {"Int": [0, 5]}, "init": 0, "req": ["G1"]},
                            {"name": "cap", "kind": "var", "type": "Var", "base": {"Int": [0, 5]}, "init": 5, "req": ["G1"]},
                        ],
                        "protection": [
                            {"var": "active", "lock": "pool"},
                            {"var": "cap", "lock": "pool"},
                        ],
                        "functions": [
                            {
                                "name": "main",
                                "kind": "normal",
                                "structured_body": [
                                    {"id": "b_scope", "kind": "scope", "funcs": ["main::w1", "main::w2"], "req": ["G1"]},
                                    {"id": "b_ret", "kind": "return"},
                                ],
                            },
                            {
                                "name": "w1",
                                "kind": "normal",
                                "form": "closure",
                                "structured_body": [
                                    {
                                        "id": "b_l1",
                                        "kind": "lock_guard",
                                        "resource": "main::pool",
                                        "req": ["G1"],
                                        "body": [
                                            {
                                                "id": "h_w1",
                                                "kind": "seq_hole",
                                                "desc": "acquire lease",
                                                "reads": ["active", "cap"],
                                                "writes": ["active"],
                                                "updates_modeled": [{"target": "active", "expr": "active + 1"}],
                                                "expected_type": "i64",
                                                "req": ["G2"],
                                            }
                                        ],
                                    },
                                    {"id": "b_r1", "kind": "return"},
                                ],
                            },
                            {
                                "name": "w2",
                                "kind": "normal",
                                "form": "closure",
                                "structured_body": [
                                    {
                                        "id": "b_l2",
                                        "kind": "lock_guard",
                                        "resource": "main::pool",
                                        "req": ["G1"],
                                        "body": [
                                            {
                                                "id": "h_w2",
                                                "kind": "seq_hole",
                                                "desc": "acquire lease",
                                                "reads": ["active", "cap"],
                                                "writes": ["active"],
                                                "updates_modeled": [{"target": "active", "expr": "active + 1"}],
                                                "expected_type": "i64",
                                                "req": ["G2"],
                                            }
                                        ],
                                    },
                                    {"id": "b_r2", "kind": "return"},
                                ],
                            },
                        ],
                    }
                ],
            }

            plan_md = (
                "# Bounded Lease Pool\n\n"
                "## 1. Goals & Formal Verification Scorecard\n"
                "Verified deadlock freedom and domain bounds `0 <= active <= cap`.\n\n"
                "## 2. Scope Boundaries & Explicit Assumptions\n"
                "| ID | Assumption |\n| :--- | :--- |\n| A1 | 2 concurrent workers |\n\n"
                "## 3. Logical Concurrency Architecture\n"
                "```mermaid\nflowchart LR\n  main[\"main\"] --> w1[\"w1\"]\n```\n"
            )

            intent_prov = ScriptedProvider([{"text": json.dumps(intent_payload)}])
            scir_prov = ScriptedProvider([{"text": json.dumps(scir_payload)}])
            bp_prov = ScriptedProvider([{"text": plan_md}])
            run_dir = root / "track_b_run"

            # Phase 1: Plan pauses cleanly at WAITING_APPROVAL
            plan_res = run_plan_workflow(
                "Two workers safely acquire leases from a bounded pool with 0 <= active <= cap.",
                out_dir=run_dir,
                engine=ConcVerifyEngine(workdir=root / "eng"),
                intent_provider=intent_prov,
                scir_provider=scir_prov,
                blueprint_provider=bp_prov,
                approve=False,
            )
            self.assertEqual(plan_res.status, "waiting_approval", plan_res.as_dict())
            self.assertEqual(plan_res.state, WorkflowState.WAITING_APPROVAL.value)
            self.assertEqual(len(intent_prov.calls), 1)
            self.assertEqual(len(scir_prov.calls), 1)

            # Phase 2: Resume from WAITING_APPROVAL with approve=True skips Stage 0-2 completely
            # and runs stepwise T1 (TypeHole LeaseTag) -> T2 (fn_main_w1) -> T3 (fn_main_w2)
            # followed by real MIR refinement + domain_invariants SMT (--require-init)!
            worker_body = "{ let mut g = shared.r_main__pool.lock().unwrap(); if g.active < g.cap { g.active += 1; } }"
            hole_prov = ScriptedProvider([
                {"text": json.dumps({"th1": "#[derive(Copy, Clone, Debug, Default, PartialEq)]\npub struct LeaseTag { pub id: i64 }"})},
                {"text": json.dumps({"fn_main_w1": worker_body})},
                {"text": json.dumps({"fn_main_w2": worker_body})},
            ])

            # Notice we pass empty intent/scir providers to PROVE Stage 0-2 is NOT re-run on resume!
            build_res = resume_workflow(
                run_dir,
                approve=True,
                engine=ConcVerifyEngine(workdir=root / "eng2"),
                intent_provider=ScriptedProvider([]),
                scir_provider=ScriptedProvider([]),
                hole_provider=hole_prov,
                require_init=True,
                taskwise=True,
            )
            self.assertEqual(build_res.resumed_from, WorkflowState.WAITING_APPROVAL.value)
            self.assertIn("intent_synthesis", build_res.skipped_stages)
            self.assertIn("model_verify", build_res.skipped_stages)
            self.assertEqual(build_res.status, "verified", build_res.as_dict())
            self.assertEqual(build_res.state, WorkflowState.VERIFIED.value)
            # Confirm real MIR + domain SMT + InitState ran and passed
            sr_meta = (build_res.build_result.static_report or {}).get("metadata") or {}
            self.assertEqual(sr_meta.get("init_status"), "verified", sr_meta)
            self.assertTrue(
                any(r.get("exit") == "Init" and r.get("verdict") == "PASS" for r in (sr_meta.get("domain") or [])),
                sr_meta,
            )

    def test_track_a_cli_resume_preserves_config_and_round_dirs_and_mcp_chains_sync_ir(self):
        from concplan.mcp.server import create_server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            crate = root / "xfer_resume"
            (crate / "src").mkdir(parents=True)
            (crate / "Cargo.toml").write_text(
                "[workspace]\n[package]\nname = 'xfer_resume'\nversion = '0.1.0'\nedition = '2024'\n",
                encoding="utf-8",
            )
            buggy_src = """use std::sync::Mutex;
struct Pair { a: u64, b: u64 }
fn transfer(m: &Mutex<Pair>, amt: u64) {
    let mut g = m.lock().unwrap();
    if g.a >= amt {
        g.a -= amt;
        g.b += amt;
    }
}
fn main() {
    let m = Mutex::new(Pair { a: 10, b: 20 });
    transfer(&m, 5);
}
"""
            fixed_src = """use std::sync::Mutex;
struct Pair { a: u64, b: u64 }
fn transfer(m: &Mutex<Pair>, amt: u64) -> Option<()> {
    let mut g = m.lock().unwrap();
    let na = g.a.checked_sub(amt)?;
    let nb = g.b.checked_add(amt)?;
    g.a = na;
    g.b = nb;
    Some(())
}
fn main() {
    let m = Mutex::new(Pair { a: 10, b: 20 });
    let _ = transfer(&m, 5);
}
"""
            (crate / "src/main.rs").write_text(buggy_src, encoding="utf-8")
            contract = {
                "name": "xfer_cons",
                "domain_invariants": [
                    {
                        "kind": "conservation",
                        "id": "sum_ok",
                        "scope": {"structs": ["Pair"]},
                        "expr_lhs": {"Bin": ["Add", {"Var": "a"}, {"Var": "b"}]},
                        "expr_rhs": {"Bin": ["Add", {"Pre": "a"}, {"Pre": "b"}]},
                    }
                ],
            }
            cpath = root / "contract.json"
            cpath.write_text(json.dumps(contract), encoding="utf-8")
            run_dir = root / "run_cli_resume"

            buf1 = io.StringIO()
            with contextlib.redirect_stdout(buf1):
                rc1 = cli_main([
                    "--out", str(run_dir),
                    "analyze", str(crate),
                    "--contract", str(cpath),
                    "--require-init",
                    "--solver", "z3",
                ])
            self.assertEqual(rc1, 1, buf1.getvalue())
            self.assertTrue((run_dir / "round_01" / "sync_ir.json").is_file())

            # Fix the crate and resume via CLI WITHOUT passing --require-init / --solver
            (crate / "src/main.rs").write_text(fixed_src, encoding="utf-8")
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli_main(["resume", str(run_dir)])
            self.assertEqual(rc2, 0, buf2.getvalue())
            res2 = json.loads(buf2.getvalue())
            self.assertEqual(res2["status"], "verified")
            self.assertEqual(res2["rounds"], 2)
            # Round 1 preserved and Round 2 written separately
            self.assertTrue((run_dir / "round_01" / "sync_ir.json").is_file())
            self.assertTrue((run_dir / "round_02" / "sync_ir.json").is_file())
            # Saved config preserved without clobbering
            cp = RunLedger.load(run_dir).checkpoint
            self.assertTrue(cp.config.get("require_init"))
            self.assertEqual(cp.config.get("solver"), "z3")

            # Verify MCP concplan_analyze_crate exposes sync_ir_path and chains into concplan_verify_domain
            srv = create_server(workdir=root / "mcp_chain")
            r_a = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "concplan_analyze_crate",
                    "arguments": {"crate_dir": str(crate), "contract": contract, "require_init": True},
                },
            })["result"]
            pay_a = r_a["structuredContent"]
            self.assertEqual(pay_a["verdict"], "PASS", pay_a)
            sync_ir_path = pay_a.get("sync_ir_path")
            self.assertTrue(sync_ir_path and Path(sync_ir_path).is_file(), pay_a)

            r_d = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "concplan_verify_domain",
                    "arguments": {"sync_ir": sync_ir_path, "contract": contract, "require_init": True},
                },
            })["result"]
            pay_d = r_d["structuredContent"]
            self.assertEqual(pay_d["verdict"], "PASS", pay_d)

    def test_live_analyze_crate_param_abba_and_inlined_unwind_traces(self):
        engine = ConcVerifyEngine()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Cross-function parameterized ABBA deadlock -> interleaving_timeline
            abba_dir = root / "param_abba"
            (abba_dir / "src").mkdir(parents=True)
            (abba_dir / "Cargo.toml").write_text(
                "[workspace]\n[package]\nname = 'param_abba'\nversion = '0.1.0'\nedition = '2024'\n",
                encoding="utf-8",
            )
            (abba_dir / "src/main.rs").write_text(
                """use std::sync::{Arc, Mutex};
fn transfer_locks(x: &Mutex<u64>, y: &Mutex<u64>) {
    let mut gx = x.lock().unwrap();
    let mut gy = y.lock().unwrap();
    *gx = *gx;
    *gy = *gy;
}
fn main() {
    let a = Arc::new(Mutex::new(1u64));
    let b = Arc::new(Mutex::new(2u64));
    let a1 = a.clone();
    let b1 = b.clone();
    let h1 = std::thread::spawn(move || transfer_locks(&a1, &b1));
    let h2 = std::thread::spawn(move || transfer_locks(&b, &a));
    h1.join().unwrap();
    h2.join().unwrap();
}
""",
                encoding="utf-8",
            )
            res_abba = engine.analyze_crate(abba_dir)
            self.assertEqual(res_abba.verdict, Verdict.FAIL, res_abba.as_dict())
            self.assertTrue(res_abba.facts.soundness_boundary.alias_complete)
            diag_abba = DiagnosticRouter.classify(res_abba)
            self.assertEqual(diag_abba.category, "lock_order_deadlock")
            fb_abba = diag_abba.to_prompt_feedback()
            self.assertIn("Interleaving Timeline:", fb_abba)
            self.assertIn("holds=[", fb_abba)
            self.assertIn("lock().unwrap()", fb_abba)

            # 2. Inlined-method UnwindExit -> counterexample pre/post summary & source_line
            inline_dir = root / "inline_unwind"
            (inline_dir / "src").mkdir(parents=True)
            (inline_dir / "Cargo.toml").write_text(
                "[workspace]\n[package]\nname = 'inline_unwind'\nversion = '0.1.0'\nedition = '2024'\n",
                encoding="utf-8",
            )
            (inline_dir / "src/main.rs").write_text(
                """use std::sync::Mutex;
struct Pair { a: u64, b: u64 }
impl Pair {
    fn debit(&mut self, amt: u64) { self.a -= amt; }
    fn credit(&mut self, amt: u64) { self.b += amt; }
}
fn transfer(m: &Mutex<Pair>, amt: u64) {
    let mut g = m.lock().unwrap();
    if g.a >= amt {
        g.debit(amt);
        g.credit(amt);
    }
}
fn main() {
    let m = Mutex::new(Pair { a: 10, b: 20 });
    transfer(&m, 5);
}
""",
                encoding="utf-8",
            )
            contract = {
                "name": "pair_sum",
                "domain_invariants": [
                    {
                        "kind": "conservation",
                        "id": "sum_ok",
                        "scope": {"structs": ["Pair"]},
                        "expr_lhs": {"Bin": ["Add", {"Var": "a"}, {"Var": "b"}]},
                        "expr_rhs": {"Bin": ["Add", {"Pre": "a"}, {"Pre": "b"}]},
                    }
                ],
            }
            res_inline = engine.analyze_crate(inline_dir, contract=contract, require_init=True)
            self.assertEqual(res_inline.verdict, Verdict.FAIL, res_inline.as_dict())
            unwind_rows = [r for r in res_inline.domain if r.verdict == "FAIL" and r.exit == "UnwindExit"]
            self.assertTrue(unwind_rows, res_inline.domain)
            cx = unwind_rows[0].counterexample
            self.assertIsNotNone(cx)
            self.assertIn("self.b += amt", cx.get("source_line") or "")
            diag_inline = DiagnosticRouter.classify(res_inline)
            self.assertEqual(diag_inline.category, "domain_invariant_fail")
            fb_inline = diag_inline.to_prompt_feedback()
            self.assertIn("post(UnwindExit):", fb_inline)
            self.assertIn("self.b += amt", fb_inline)

            # 3. MCP concplan_analyze_crate trims raw `locations` by default (saving tokens)
            #    while preserving `sync_ir_path`, `diagnosis`, and `include_locations=True` opt-in.
            from concplan.mcp.server import create_server

            srv = create_server(workdir=Path(tmp) / "mcp-slim")
            slim = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "concplan_analyze_crate",
                    "arguments": {"crate_dir": str(inline_dir), "contract": contract, "require_init": True},
                },
            })["result"]["structuredContent"]
            self.assertEqual(slim["verdict"], "FAIL")
            self.assertNotIn("locations", slim)
            self.assertGreater(slim.get("locations_count", 0), 0)
            self.assertTrue(Path(slim["sync_ir_path"]).is_file())
            full = srv.handle_message({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "concplan_analyze_crate",
                    "arguments": {
                        "crate_dir": str(inline_dir),
                        "contract": contract,
                        "require_init": True,
                        "include_locations": True,
                    },
                },
            })["result"]["structuredContent"]
            self.assertIn("locations", full)
            self.assertIsInstance(full["locations"], dict)


if __name__ == "__main__":
    unittest.main()
