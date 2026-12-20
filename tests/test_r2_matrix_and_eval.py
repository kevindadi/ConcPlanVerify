"""R2 P0-4 & P1 regression tests: matrix fairness, importer, cluster bootstrap, clause RC/RF & offline arms."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.eval.experiment_matrix import (
    ARMS_BY_ID,
    enumerate_experiment_matrix,
    import_external_agent_artifact,
    paired_task_cluster_bootstrap,
    validate_matrix_fairness,
)
from concplan.eval.frozen_evaluator import (
    EVALUATOR_VERSION,
    FrozenEvaluationSpec,
    FrozenEvaluator,
    GeneratorTaskInput,
)


def _sample_matrix_and_rows() -> tuple[dict, list[dict]]:
    catalog = {
        "catalog_id": "synthetic_demo_catalog",
        "tasks": [{"task_id": f"task_{i}"} for i in range(6)],
    }
    manifest = enumerate_experiment_matrix(catalog=catalog, models=("offline_scripted_fixture",))
    contract_hashes = {"task_0": "a" * 64, "task_1": "b" * 64}
    rows: list[dict] = []
    for task_id in ("task_0", "task_1"):
        for arm_id in ("A0_direct_gen", "A5_v8_full", "A6_v8_no_explore"):
            rows.append(
                {
                    "task_id": task_id,
                    "arm_id": arm_id,
                    "model_id": "offline_scripted_fixture",
                    "rep": 0,
                    "data_source_kind": "offline_scripted_fixture",
                    "tool_version": "v8",
                    "evaluator_version": EVALUATOR_VERSION,
                    "contract_sha256": contract_hashes[task_id],
                    "budget_cap": dict(ARMS_BY_ID[arm_id].budget_policy),
                    "actual_consumption": {"calls": 1, "input_tokens": 0, "output_tokens": 0},
                    "evaluator_status": "pass" if arm_id == "A5_v8_full" else "fail",
                    "rf_all_contribution": 1.0 if arm_id == "A5_v8_full" else 0.0,
                }
            )
    return manifest, rows


class R2MatrixAndEvalTests(unittest.TestCase):
    def test_fairness_rejects_empty_singleton_duplicate_missing_manifest_and_contract_mismatch(self) -> None:
        manifest, rows = _sample_matrix_and_rows()

        self.assertFalse(validate_matrix_fairness([])["comparable"])
        self.assertFalse(validate_matrix_fairness(rows[:1])["comparable"])
        self.assertFalse(validate_matrix_fairness(rows + [rows[0]])["comparable"])
        self.assertFalse(
            validate_matrix_fairness([rows[0], {**rows[1], "contract_sha256": "MISMATCH"}])["comparable"]
        )
        # Missing cells relative to 60-cell declared manifest -> manifest_complete False.
        rep_vs_manifest = validate_matrix_fairness(rows, manifest=manifest)
        self.assertFalse(rep_vs_manifest["manifest_complete"])

    def test_importer_rejects_wrong_task_and_empty_completed_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "probe.json"
            f.write_text(json.dumps({"schema": "concir-external-agent-artifact/1", "task_id": "different"}), encoding="utf-8")
            with self.assertRaises(ValueError):
                import_external_agent_artifact(f, task_id="requested")

            f2 = Path(td) / "empty_done.json"
            f2.write_text(
                json.dumps({"schema": "concir-external-agent-artifact/1", "task_id": "requested", "status": "completed"}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                import_external_agent_artifact(f2, task_id="requested")

    def test_cluster_bootstrap_excludes_unexecuted_and_separates_single_task_descriptive_from_inference(self) -> None:
        not_exec = {"task_id": "t1", "arm_id": "A9", "evaluator_status": "not_executed", "rf_all_contribution": None}
        passed = {"task_id": "t1", "arm_id": "A5", "evaluator_status": "pass", "rf_all_contribution": 1.0}

        b0 = paired_task_cluster_bootstrap([not_exec], [passed], iters=100)
        self.assertEqual(b0["n_valid_pairs"], 0)
        self.assertIsNone(b0["mean_delta"])
        self.assertIsNone(b0["ci95"])
        self.assertFalse(b0["excludes_zero"])

        # Single real executed task gives descriptive delta only (NO CI / NO excludes_zero!).
        real_zero = {"task_id": "t1", "arm_id": "A0", "evaluator_status": "fail", "rf_all_contribution": 0.0}
        b1 = paired_task_cluster_bootstrap([real_zero], [passed], iters=100)
        self.assertEqual(b1["n_valid_pairs"], 1)
        self.assertEqual(b1["mean_delta"], 1.0)
        self.assertIsNone(b1["ci95"])
        self.assertFalse(b1["excludes_zero"])
        self.assertFalse(b1["inferential_valid"])

    def test_clause_level_rc_rf_distinctions_match_p1_specification(self) -> None:
        # Case 1: 1 clause with 2 decidable predicates (1 PASS, 1 FAIL) -> RC = 1.0, RF = 0.0.
        score_one_clause = FrozenEvaluator.compute_clause_scores(
            clauses=["C1"],
            clause_to_predicates={"C1": ["p1", "p2"]},
            predicate_outcomes={"p1": "PASS", "p2": "FAIL"},
        )
        self.assertEqual(score_one_clause["rc"], 1.0)
        self.assertEqual(score_one_clause["rf"], 0.0)

        # Case 2: 2 clauses, 1 fully passed, 1 unmapped -> RC = 0.5, RF = 0.5.
        score_half = FrozenEvaluator.compute_clause_scores(
            clauses=["C1", "C2"],
            clause_to_predicates={"C1": ["p1"]},
            predicate_outcomes={"p1": "PASS"},
        )
        self.assertEqual(score_half["rc"], 0.5)
        self.assertEqual(score_half["rf"], 0.5)

        # Case 3: 0 clauses -> RC = None, RF = None (never 1.0!).
        score_empty = FrozenEvaluator.compute_clause_scores(clauses=[], clause_to_predicates={}, predicate_outcomes={})
        self.assertIsNone(score_empty["rc"])
        self.assertIsNone(score_empty["rf"])

    def test_p1_offline_control_flow_runner_and_arm_invariant_common_rust_evaluator(self) -> None:
        from concplan.core.concir_client import ConcirClient
        from concplan.core.toolchain import find_spn
        from concplan.eval.offline_runner import run_offline_control_flow_matrix
        from concplan.eval.rust_clause_evaluator import evaluate_rust_crate_against_clauses
        from tests._helpers import real_binary

        binary = real_binary()
        if binary is None:
            self.skipTest("concir-backend binary required")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cl = ConcirClient(binary, workdir=root / "calls")

            # P1.1: Genuine offline control-flow matrix over A0, A5, A6, A7, A8.
            out = run_offline_control_flow_matrix(client=cl, out_dir=root / "matrix")
            self.assertTrue(out["fairness"]["comparable"], out["fairness"])
            self.assertTrue(out["fairness"]["manifest_complete"], out["fairness"])
            by_arm_task = {(r["arm_id"], r["task_id"]): r for r in out["records"]}
            self.assertEqual(len(by_arm_task), 10)
            self.assertEqual(by_arm_task[("A0_direct_gen", "task_lock_order")]["evaluator_status"], "fail")
            self.assertEqual(by_arm_task[("A5_v8_full", "task_lock_order")]["evaluator_status"], "pass")
            self.assertEqual(by_arm_task[("A5_v8_full", "task_channel_handshake")]["evaluator_status"], "pass")
            self.assertEqual(by_arm_task[("A6_v8_no_explore", "task_lock_order")]["evaluator_status"], "fail")
            self.assertEqual(by_arm_task[("A7_v8_no_req_preservation", "task_lock_order")]["evaluator_status"], "fail")
            self.assertEqual(by_arm_task[("A8_v8_no_localization", "task_lock_order")]["evaluator_status"], "fail")
            self.assertEqual(by_arm_task[("A5_v8_full", "task_lock_order")]["clause_rc"], 1.0)
            self.assertEqual(by_arm_task[("A5_v8_full", "task_lock_order")]["clause_rf"], 1.0)
            self.assertFalse(out["boot_a5_vs_a0"]["inferential_valid"])
            self.assertEqual(out["boot_a5_vs_a0"]["n_valid_pairs"], 2)
            self.assertAlmostEqual(out["boot_a5_vs_a0"]["mean_delta"], 0.75, places=4)

            # P1.2: Standalone common Rust clause evaluator across 3 real Rust crates + arm invariance.
            spn_bin = find_spn()
            if spn_bin is None:
                self.skipTest("spn binary required")

            spec = {
                "program": "rust_eval",
                "version": "4.0.0",
                "entry": "main::main",
                "modules": [{
                    "name": "main",
                    "resources": [
                        {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                        {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    ],
                    "functions": [
                        {
                            "name": "main",
                            "kind": "normal",
                            "body": [
                                {"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"},
                                {"sid": "s2", "kind": "join", "handle": "h1"},
                                {"sid": "s3", "kind": "return"},
                            ],
                        },
                        {
                            "name": "w1",
                            "kind": "normal",
                            "body": [
                                {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                                {"sid": "s2", "kind": "mutex_lock", "resource": "b"},
                                {"sid": "s3", "kind": "mutex_unlock", "resource": "b"},
                                {"sid": "s4", "kind": "mutex_unlock", "resource": "a"},
                                {"sid": "s5", "kind": "return"},
                            ],
                        },
                    ],
                }],
            }
            contract = {
                "name": "rust_eval_c",
                "properties": [{"id": "dl", "kind": "deadlock_free"}],
                "preserved": [{
                    "kind": "reachable",
                    "description": "w1 holds a and b simultaneously",
                    "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                }],
            }
            clauses = ["C_deadlock", "C_joint"]
            mapping = {"C_deadlock": ["deadlock_free"], "C_joint": ["w1 holds a and b simultaneously"]}

            def _make_crate(name: str, main_rs: str) -> Path:
                cdir = root / name
                (cdir / "src").mkdir(parents=True, exist_ok=True)
                (cdir / "Cargo.toml").write_text(f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
                (cdir / "src" / "main.rs").write_text(main_rs, encoding="utf-8")
                return cdir

            # 1) Joint Rust passes both C_deadlock and C_joint (RC=1.0, RF=1.0), invariant to arm/accepted.
            c_ok = _make_crate("c_ok", 'use std::sync::{Arc, Mutex};\nstruct S { a: Mutex<()>, b: Mutex<()> }\nfn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\nfn main() { let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) }); let s1 = Arc::clone(&s); std::thread::spawn(move || w1(s1)).join().unwrap(); }\n')
            ev_a0 = evaluate_rust_crate_against_clauses(crate_dir=c_ok, spec_program=spec, frozen_contract=contract, clauses=clauses, clause_to_predicates=mapping, concir_client=cl, spn_binary=spn_bin, arm_id="A0_direct_gen", method_accepted=False)
            ev_a5 = evaluate_rust_crate_against_clauses(crate_dir=c_ok, spec_program=spec, frozen_contract=contract, clauses=clauses, clause_to_predicates=mapping, concir_client=cl, spn_binary=spn_bin, arm_id="A5_v8_full", method_accepted=True)
            self.assertEqual(ev_a0["rc"], 1.0)
            self.assertEqual(ev_a0["rf"], 1.0)
            self.assertEqual(ev_a0["clause_statuses"], ev_a5["clause_statuses"])
            self.assertEqual(ev_a0["predicate_outcomes"], ev_a5["predicate_outcomes"])

            # 2) Early release Rust fails C_joint -> RF=0.5 even when tagged A5 accepted=True.
            c_early = _make_crate("c_early", 'use std::sync::{Arc, Mutex};\nstruct S { a: Mutex<()>, b: Mutex<()> }\nfn w1(s: Arc<S>) { { let _a = s.a.lock().unwrap(); } { let _b = s.b.lock().unwrap(); } }\nfn main() { let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) }); let s1 = Arc::clone(&s); std::thread::spawn(move || w1(s1)).join().unwrap(); }\n')
            ev_early = evaluate_rust_crate_against_clauses(crate_dir=c_early, spec_program=spec, frozen_contract=contract, clauses=clauses, clause_to_predicates=mapping, concir_client=cl, spn_binary=spn_bin, arm_id="A5_v8_full", method_accepted=True)
            self.assertEqual(ev_early["rf"], 0.5)
            self.assertEqual(ev_early["clause_statuses"]["C_joint"], "fail")

            # 3) Uncompilable Rust fails compile -> RF=0.0 regardless of arm.
            c_bad = _make_crate("c_bad", "fn main() { let x: i32 = \"broken\"; }\n")
            ev_bad = evaluate_rust_crate_against_clauses(crate_dir=c_bad, spec_program=spec, frozen_contract=contract, clauses=clauses, clause_to_predicates=mapping, concir_client=cl, spn_binary=spn_bin, arm_id="A5_v8_full", method_accepted=True)
            self.assertEqual(ev_bad["static_status"], "fail_compile")
            self.assertEqual(ev_bad["rf"], 0.0)


if __name__ == "__main__":
    unittest.main()
