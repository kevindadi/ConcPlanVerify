"""R3 P0-2 regression tests: strict clause mapping, Rust scoring provenance & model/impl separation."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_spn
from concplan.eval.frozen_evaluator import (
    EVALUATOR_VERSION,
    FrozenEvaluationSpec,
    FrozenEvaluator,
    GeneratorTaskInput,
    build_clause_predicate_map,
)
from concplan.eval.offline_runner import _task_fixtures
from concplan.eval.rust_clause_evaluator import evaluate_rust_crate_against_clauses
from tests._helpers import real_binary


def _make_crate(root: Path, name: str, main_rs: str) -> Path:
    crate = root / name
    (crate / "src").mkdir(parents=True, exist_ok=True)
    (crate / "Cargo.toml").write_text(
        f'[package]\nname = "{name}"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (crate / "src" / "main.rs").write_text(main_rs, encoding="utf-8")
    return crate


class R3RustAndClauseScoringTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concir-backend binary required")
        cls.spn_bin = find_spn()

    def test_cir_clause_mapping_and_scoring_rules(self) -> None:
        self.assertNotEqual(EVALUATOR_VERSION, "concplan-frozen-evaluator/r1")
        task = _task_fixtures()[0]
        with tempfile.TemporaryDirectory() as td:
            cl = ConcirClient(self.binary, workdir=Path(td) / "calls")
            gen = GeneratorTaskInput(task["task_id"], task["nl_spec"], {}, [], "v8-r3", "test")

            # 1) Conjunctive two-pred-one-clause: G1 passes, `other` fails -> RC=1.0, RF=0.0, delivery=0.0.
            c_conj = {
                "name": "conj",
                "properties": [
                    {"id": "G1", "kind": "deadlock_free", "req": ["G1"]},
                    {
                        "id": "other",
                        "kind": "safety",
                        "invariant": {"kind": "mutex_free", "resource": "main::a"},
                        "req": ["G1"],
                    },
                ],
            }
            frozen_conj = FrozenEvaluationSpec(
                task_id=task["task_id"],
                frozen_contract=c_conj,
                requirements_clauses={"G1": "Deadlock-free and mutex a free"},
            )
            cmap = build_clause_predicate_map(frozen_conj, strict=True)
            self.assertEqual(cmap["G1"], ["G1", "other"])
            row_conj = FrozenEvaluator().evaluate_cir_candidate(
                arm_id="A5_v8_full",
                model_id="test",
                gen_input=gen,
                eval_spec=frozen_conj,
                candidate_cir=task["safe_scir"],
                method_accepted=True,
                client=cl,
                data_source_kind="offline_scripted_fixture",
                tool_version="v8-r3",
            )
            self.assertEqual(row_conj["clause_rc"], 1.0, row_conj)
            self.assertEqual(row_conj["clause_rf"], 0.0, row_conj)
            self.assertEqual(row_conj["rf_all_contribution"], 0.0, row_conj)
            self.assertEqual(row_conj["delivery_lower_bound"], 0.0, row_conj)
            self.assertEqual(row_conj["property_pass_rate"], 0.5, row_conj)

            # Method rejection changes delivery ONLY, never candidate clause verdicts.
            row_rej = FrozenEvaluator().evaluate_cir_candidate(
                arm_id="A0_direct_gen",
                model_id="test",
                gen_input=gen,
                eval_spec=frozen_conj,
                candidate_cir=task["safe_scir"],
                method_accepted=False,
                client=cl,
                data_source_kind="offline_scripted_fixture",
                tool_version="v8-r3",
            )
            self.assertEqual(row_rej["candidate_clause_rf"], row_conj["candidate_clause_rf"])
            self.assertEqual(row_rej["clause_scores"], row_conj["clause_scores"])
            self.assertEqual(row_rej["rf_all_contribution"], 0.0)

            # 2) Two satisfied, third unmapped -> RC=RF=delivery=2/3 (0.6667), NOT 1.0.
            base_c = {
                "name": "two_of_three",
                "properties": [
                    {"id": "G1", "kind": "deadlock_free", "req": ["G1"]},
                    {
                        "id": "G2",
                        "kind": "always_reachable",
                        "goal": {"kind": "function_completed", "function": "main::w1"},
                        "req": ["G2"],
                    },
                ],
            }
            frozen_unmap = FrozenEvaluationSpec(
                task_id=task["task_id"],
                frozen_contract=base_c,
                requirements_clauses={"G1": "dl", "G2": "w1", "G3": "unmapped clause"},
            )
            row_unmap = FrozenEvaluator().evaluate_cir_candidate(
                arm_id="A5_v8_full",
                model_id="test",
                gen_input=gen,
                eval_spec=frozen_unmap,
                candidate_cir=task["safe_scir"],
                method_accepted=True,
                client=cl,
                data_source_kind="offline_scripted_fixture",
                tool_version="v8-r3",
            )
            self.assertEqual(row_unmap["clause_rc"], 0.6667, row_unmap)
            self.assertEqual(row_unmap["clause_rf"], 0.6667, row_unmap)
            self.assertEqual(row_unmap["requirement_coverage"], 0.6667, row_unmap)
            self.assertEqual(row_unmap["rf_all_contribution"], 0.6667, row_unmap)

            # 3) Two decidable and both fail -> RC=1.0, RF=0.0, requirement_coverage=1.0!
            row_fail = FrozenEvaluator().evaluate_cir_candidate(
                arm_id="A5_v8_full",
                model_id="test",
                gen_input=gen,
                eval_spec=FrozenEvaluationSpec(
                    task_id=task["task_id"],
                    frozen_contract=base_c,
                    requirements_clauses={"G1": "dl", "G2": "w1"},
                ),
                candidate_cir=task["buggy_scir"],
                method_accepted=True,
                client=cl,
                data_source_kind="offline_scripted_fixture",
                tool_version="v8-r3",
            )
            self.assertEqual(row_fail["clause_rc"], 1.0, row_fail)
            self.assertEqual(row_fail["requirement_coverage"], 1.0, row_fail)
            self.assertEqual(row_fail["clause_rf"], 0.0, row_fail)
            self.assertEqual(row_fail["rf_all_contribution"], 0.0, row_fail)

            # 4) Distinctions: unwitnessed_bounded (existential completed bounded sampling -> covered, not satisfied)
            #    vs truncated universal (neither covered nor satisfied) vs unsupported vs unmapped vs error.
            dist = FrozenEvaluator.compute_clause_scores(
                clauses=["C_pass", "C_unwit_ex", "C_trunc_univ", "C_unsup", "C_unmap", "C_err"],
                clause_to_predicates={
                    "C_pass": ["p1"],
                    "C_unwit_ex": ["p2"],
                    "C_trunc_univ": ["p3"],
                    "C_unsup": ["p4"],
                    "C_err": ["p5"],
                },
                predicate_outcomes={
                    "p1": "PASS",
                    "p2": "UNWITNESSED_BOUNDED",
                    "p3": "TRUNCATED",
                    "p4": "UNSUPPORTED",
                    "p5": "ERROR",
                },
            )
            self.assertEqual(dist["clause_statuses"]["C_unwit_ex"], "unwitnessed_bounded")
            self.assertEqual(dist["clause_statuses"]["C_trunc_univ"], "truncated")
            self.assertEqual(dist["clause_statuses"]["C_unsup"], "unsupported")
            self.assertEqual(dist["clause_statuses"]["C_unmap"], "unmapped")
            self.assertEqual(dist["clause_statuses"]["C_err"], "error")
            self.assertEqual(dist["covered_clauses"], 2)  # C_pass + C_unwit_ex ONLY!
            self.assertEqual(dist["satisfied_clauses"], 1)  # C_pass ONLY!

    def test_rust_evaluator_rejects_dangling_renaming_borrowing_and_compile_masking(self) -> None:
        if self.spn_bin is None:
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
        joint_rs = (
            "use std::sync::{Arc, Mutex};\n"
            "struct S { a: Mutex<()>, b: Mutex<()> }\n"
            "fn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\n"
            "fn main() { let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) }); let s1 = Arc::clone(&s); std::thread::spawn(move || w1(s1)).join().unwrap(); }\n"
        )
        early_rs = joint_rs.replace("let _a = s.a.lock().unwrap();", "{ let _a = s.a.lock().unwrap(); }")
        contract = {
            "name": "c",
            "properties": [{"id": "dl", "kind": "deadlock_free"}],
            "preserved": [
                {
                    "kind": "reachable",
                    "description": "joint",
                    "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                }
            ],
        }

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cl = ConcirClient(self.binary, workdir=root / "calls")

            c_joint = _make_crate(root, "joint_c", joint_rs)
            c_early = _make_crate(root, "early_c", early_rs)
            c_bad = _make_crate(root, "bad_c", 'fn main() { let x: i32 = "oops"; }\n')

            # 1) Dangling mapping rejected in strict mode; in non-strict mode unmapped scores 0 while valid keeps verdict.
            bad_map = {"safety": ["dl"], "acquire": ["joint"], "ghost": ["nonexistent_id"]}
            with self.assertRaises(ValueError):
                evaluate_rust_crate_against_clauses(
                    crate_dir=c_joint,
                    spec_program=spec,
                    frozen_contract=contract,
                    clauses=list(bad_map),
                    clause_to_predicates=bad_map,
                    concir_client=cl,
                    spn_binary=self.spn_bin,
                    strict_mapping=True,
                )
            ev_lenient = evaluate_rust_crate_against_clauses(
                crate_dir=c_joint,
                spec_program=spec,
                frozen_contract=contract,
                clauses=list(bad_map),
                clause_to_predicates=bad_map,
                concir_client=cl,
                spn_binary=self.spn_bin,
                strict_mapping=False,
            )
            self.assertEqual(ev_lenient["clause_statuses"]["safety"], "pass")
            self.assertEqual(ev_lenient["clause_statuses"]["acquire"], "pass")
            self.assertEqual(ev_lenient["clause_statuses"]["ghost"], "unmapped")
            self.assertAlmostEqual(ev_lenient["rf"], 2 / 3, places=3)

            # 2) Joint Rust with safety property `no_joint = never_holds_all` MUST FAIL `no_joint` on impl!
            c_safety = {
                "name": "c_safety",
                "properties": [
                    {"id": "dl", "kind": "deadlock_free"},
                    {
                        "id": "no_joint",
                        "kind": "safety",
                        "invariant": {
                            "kind": "never_holds_all",
                            "function": "main::w1",
                            "resources": ["main::a", "main::b"],
                        },
                    },
                ],
                "preserved": [],
            }
            ev_js = evaluate_rust_crate_against_clauses(
                crate_dir=c_joint,
                spec_program=spec,
                frozen_contract=c_safety,
                clauses=["safety", "no_joint"],
                clause_to_predicates={"safety": ["dl"], "no_joint": ["no_joint"]},
                concir_client=cl,
                spn_binary=self.spn_bin,
            )
            self.assertEqual(ev_js["static_status"], "fail", ev_js)
            self.assertEqual(ev_js["clause_statuses"]["safety"], "pass", ev_js)
            self.assertEqual(ev_js["clause_statuses"]["no_joint"], "fail", ev_js)
            self.assertEqual(ev_js["rc"], 1.0)
            self.assertEqual(ev_js["rf"], 0.5)

            # 3) Renaming predicate description to `deadlock_joint` MUST NOT swap dl=FAIL & joint=PASS!
            c_ren = copy.deepcopy(contract)
            c_ren["preserved"][0]["description"] = "deadlock_joint"
            ev_early = evaluate_rust_crate_against_clauses(
                crate_dir=c_early,
                spec_program=spec,
                frozen_contract=contract,
                clauses=["safety", "acquire"],
                clause_to_predicates={"safety": ["dl"], "acquire": ["joint"]},
                concir_client=cl,
                spn_binary=self.spn_bin,
            )
            ev_early_ren = evaluate_rust_crate_against_clauses(
                crate_dir=c_early,
                spec_program=spec,
                frozen_contract=c_ren,
                clauses=["safety", "acquire"],
                clause_to_predicates={"safety": ["dl"], "acquire": ["deadlock_joint"]},
                concir_client=cl,
                spn_binary=self.spn_bin,
            )
            self.assertEqual(ev_early["clause_statuses"], {"safety": "pass", "acquire": "fail"})
            self.assertEqual(ev_early_ren["clause_statuses"], {"safety": "pass", "acquire": "fail"})
            self.assertEqual(ev_early["rf"], 0.5)
            self.assertEqual(ev_early_ren["rf"], 0.5)

            # 4) Rust compile failure -> compile_error, RC=0.0, RF=0.0, delivery_lower_bound=0.0.
            ev_bad = evaluate_rust_crate_against_clauses(
                crate_dir=c_bad,
                spec_program=spec,
                frozen_contract=contract,
                clauses=["safety", "acquire"],
                clause_to_predicates={"safety": ["dl"], "acquire": ["joint"]},
                concir_client=cl,
                spn_binary=self.spn_bin,
                arm_id="A5_v8_full",
                method_accepted=True,
            )
            self.assertEqual(ev_bad["static_status"], "fail_compile", ev_bad)
            self.assertEqual(ev_bad["failure_category"], "compile_error", ev_bad)
            self.assertEqual(ev_bad["rc"], 0.0, ev_bad)
            self.assertEqual(ev_bad["rf"], 0.0, ev_bad)
            self.assertEqual(ev_bad["delivery_lower_bound"], 0.0, ev_bad)


if __name__ == "__main__":
    unittest.main()
