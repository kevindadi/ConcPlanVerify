"""R4 P0-3 regression tests: deep-frozen FrozenEvaluationSpec, explicit req precedence, invalid config rejection, and order-independent pairing."""

from __future__ import annotations

import copy
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_concir_backend
from concplan.eval.experiment_matrix import (
    ARMS_BY_ID,
    enumerate_experiment_matrix,
    paired_task_cluster_bootstrap,
    validate_matrix_fairness,
)
from concplan.eval.frozen_evaluator import (
    EVALUATOR_VERSION,
    FrozenEvaluationSpec,
    FrozenEvaluator,
    GeneratorTaskInput,
    build_clause_predicate_map_with_meta,
)
from concplan.eval.offline_runner import _task_fixtures


class TestR4FrozenEvalAndPairing(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        binary = find_concir_backend()
        if binary is None:
            raise unittest.SkipTest("concir-backend binary unavailable")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.client = ConcirClient(binary, workdir=Path(cls._tmp.name) / "calls")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_deep_freeze_and_verify_integrity_catch_tampering(self) -> None:
        task = _task_fixtures()[0]
        spec = FrozenEvaluationSpec(
            task_id=task["task_id"],
            frozen_contract=task["frozen_contract"],
            requirements_clauses=task["clauses"],
        )
        # In-place mutation via dict/list methods must raise TypeError.
        with self.assertRaises(TypeError):
            spec.frozen_contract["properties"].pop()  # type: ignore[attr-defined]
        with self.assertRaises(TypeError):
            spec.requirements_clauses.pop("G3")  # type: ignore[attr-defined]
        with self.assertRaises(TypeError):
            spec.frozen_contract["properties"][0]["id"] = "tampered"  # type: ignore[index]

        # Bypassing __setattr__ with object.__setattr__ must be caught by verify_integrity()!
        tampered = copy.deepcopy(spec)
        self.assertIsInstance(tampered, FrozenEvaluationSpec)
        spec_mut = FrozenEvaluationSpec(
            task_id=task["task_id"],
            frozen_contract=task["frozen_contract"],
            requirements_clauses=task["clauses"],
        )
        object.__setattr__(spec_mut, "requirements_clauses", {"G1": "Deadlock-free"})
        with self.assertRaises(ValueError):
            spec_mut.verify_integrity()

        # Supplying mismatched contract_sha256 or eval_spec_sha256 at init must raise ValueError.
        with self.assertRaises(ValueError):
            FrozenEvaluationSpec(
                task_id=task["task_id"],
                frozen_contract=task["frozen_contract"],
                requirements_clauses=task["clauses"],
                contract_sha256="0" * 64,
            )

    def test_explicit_req_takes_strict_precedence_over_swapped_property_ids(self) -> None:
        task = _task_fixtures()[0]
        swapped = copy.deepcopy(task["frozen_contract"])
        props = swapped["properties"]
        p_g1 = next(p for p in props if p["id"] == "G1")
        p_g3 = next(p for p in props if p["id"] == "G3")
        p_g1["id"], p_g3["id"] = "G3", "G1"
        spec = FrozenEvaluationSpec(
            task_id=task["task_id"],
            frozen_contract=swapped,
            requirements_clauses={"G1": task["clauses"]["G1"], "G3": task["clauses"]["G3"]},
        )
        # Keep only G1 & G3 properties so mapping validation is tight.
        swapped_two = copy.deepcopy(swapped)
        swapped_two["properties"] = [p for p in swapped_two["properties"] if p["req"] in (["G1"], ["G3"])]
        spec_two = FrozenEvaluationSpec(
            task_id=task["task_id"],
            frozen_contract=swapped_two,
            requirements_clauses={"G1": task["clauses"]["G1"], "G3": task["clauses"]["G3"]},
        )
        cmap, fallbacks = build_clause_predicate_map_with_meta(spec_two, strict=True)
        self.assertEqual(cmap, {"G1": ["G3"], "G3": ["G1"]})
        self.assertEqual(fallbacks, [])

        # Evaluate noop program (deadlock_free PASS, joint holds FAIL) -> RC=1.0, RF=0.5!
        noop = copy.deepcopy(task["safe_scir"])
        for fn in noop["modules"][0]["functions"][1:]:
            fn["body"] = [{"sid": "s1", "kind": "return"}]
        gen = GeneratorTaskInput(
            task_id=task["task_id"],
            requirements_text=task["nl_spec"],
            budget_cap={},
            allowed_feedback_channels=[],
            tool_version="v8-r4",
            prompt_transform_version="p1",
        )
        rec = FrozenEvaluator().evaluate_cir_candidate(
            arm_id="swap_test",
            model_id="offline_scripted_fixture",
            gen_input=gen,
            eval_spec=spec_two,
            candidate_cir=noop,
            method_accepted=True,
            client=self.client,
            tool_version="v8-r4",
        )
        self.assertEqual(rec["clause_rc"], 1.0)
        self.assertEqual(rec["clause_rf"], 0.5)
        self.assertEqual(rec["clause_scores"]["clause_statuses"], {"G1": "pass", "G3": "fail"})

    def test_duplicate_predicate_ids_rejected_strictly(self) -> None:
        task = _task_fixtures()[0]
        dup_contract = copy.deepcopy(task["frozen_contract"])
        dup_contract["properties"].append(copy.deepcopy(dup_contract["properties"][0]))
        dup_spec = FrozenEvaluationSpec(
            task_id=task["task_id"],
            frozen_contract=dup_contract,
            requirements_clauses=task["clauses"],
        )
        with self.assertRaises(ValueError):
            dup_spec.verify_integrity()

    def test_fairness_and_bootstrap_enforce_protocol_budget_and_duplicate_order_independence(self) -> None:
        task = _task_fixtures()[0]
        eval_spec = FrozenEvaluationSpec(
            task_id=task["task_id"],
            frozen_contract=task["frozen_contract"],
            requirements_clauses=task["clauses"],
        )
        manifest = enumerate_experiment_matrix(
            catalog={"catalog_id": "test_cat", "tasks": [{"task_id": "t1"}, {"task_id": "t2"}]},
            models=["m1"],
            arms=["A0_direct_gen", "A5_v8_full"],
            reps=1,
            task_protocols={
                "t1": {"eval_spec_sha256": eval_spec.eval_spec_sha256, "contract_sha256": eval_spec.contract_sha256},
                "t2": {"eval_spec_sha256": eval_spec.eval_spec_sha256, "contract_sha256": eval_spec.contract_sha256},
            },
        )

        def _rec(arm: str, task_id: str, val: float, *, esha: str = eval_spec.eval_spec_sha256, cap: int | None = None, calls: int = 1, status: str = "pass") -> dict:
            bcap = dict(ARMS_BY_ID[arm].budget_policy)
            if cap is not None:
                bcap["max_model_calls"] = cap
            return {
                "arm_id": arm,
                "task_id": task_id,
                "model_id": "m1",
                "rep": 0,
                "evaluator_version": EVALUATOR_VERSION,
                "tool_version": "v8-r4",
                "data_source_kind": "live_api_test",
                "contract_sha256": eval_spec.contract_sha256,
                "eval_spec_sha256": esha,
                "evaluator_status": status,
                "evaluable": status == "pass",
                "rf_all_contribution": val,
                "budget_cap": bcap,
                "actual_consumption": {"calls": calls},
            }

        # 1. Tampered eval_spec_sha256 on A5 -> comparable=False, protocol_mismatches non-empty, excluded from bootstrap.
        recs_bad_proto = [
            _rec("A0_direct_gen", "t1", 0.25),
            _rec("A0_direct_gen", "t2", 0.25),
            _rec("A5_v8_full", "t1", 1.0, esha="f" * 64),
            _rec("A5_v8_full", "t2", 1.0, esha="f" * 64),
        ]
        fair_p = validate_matrix_fairness(recs_bad_proto, manifest=manifest)
        self.assertFalse(fair_p["comparable"])
        self.assertTrue(len(fair_p["protocol_mismatches"]) > 0)
        boot_p = paired_task_cluster_bootstrap(
            [r for r in recs_bad_proto if r["arm_id"] == "A0_direct_gen"],
            [r for r in recs_bad_proto if r["arm_id"] == "A5_v8_full"],
            manifest=manifest,
            iters=100,
        )
        self.assertEqual(boot_p["n_valid_pairs"], 0)
        self.assertTrue(len(boot_p["excluded_protocol_mismatch"]) > 0)

        # 2. Self-reported budget_cap=999 & calls=999 -> caught against authoritative manifest/ARMS_BY_ID!
        recs_bad_budget = [
            _rec("A0_direct_gen", "t1", 0.25),
            _rec("A0_direct_gen", "t2", 0.25),
            _rec("A5_v8_full", "t1", 1.0, cap=999, calls=999),
            _rec("A5_v8_full", "t2", 1.0),
        ]
        fair_b = validate_matrix_fairness(recs_bad_budget, manifest=manifest)
        self.assertFalse(fair_b["comparable"])
        self.assertTrue(len(fair_b["budget_violations"]) > 0)
        boot_b = paired_task_cluster_bootstrap(
            [r for r in recs_bad_budget if r["arm_id"] == "A0_direct_gen"],
            [r for r in recs_bad_budget if r["arm_id"] == "A5_v8_full"],
            manifest=manifest,
            iters=100,
        )
        self.assertEqual(boot_b["n_valid_pairs"], 1)
        self.assertTrue(len(boot_b["excluded_budget_violations"]) > 0)

        # 3. Duplicate rows -> order-independent ValueError regardless of order!
        a_rows = [_rec("A0_direct_gen", "t1", 0.25)]
        b_dup_1 = [_rec("A5_v8_full", "t1", 0.5), _rec("A5_v8_full", "t1", 1.0)]
        b_dup_2 = list(reversed(b_dup_1))
        with self.assertRaises(ValueError):
            paired_task_cluster_bootstrap(a_rows, b_dup_1, manifest=manifest)
        with self.assertRaises(ValueError):
            paired_task_cluster_bootstrap(a_rows, b_dup_2, manifest=manifest)

        # 4. invalid_eval_config rejected by both fairness and bootstrap.
        recs_inv = [
            _rec("A0_direct_gen", "t1", 0.25),
            _rec("A5_v8_full", "t1", 0.0, status="invalid_eval_config"),
        ]
        fair_i = validate_matrix_fairness(recs_inv, manifest=manifest)
        self.assertFalse(fair_i["fair"])
        self.assertTrue(len(fair_i["invalid_eval_configs"]) > 0)
        with self.assertRaises(ValueError):
            paired_task_cluster_bootstrap([recs_inv[0]], [recs_inv[1]], manifest=manifest)

        # 5. Legitimate permutation gives identical bootstrap result.
        a_ok = [_rec("A0_direct_gen", "t1", 0.25), _rec("A0_direct_gen", "t2", 0.5)]
        b_ok = [_rec("A5_v8_full", "t1", 1.0), _rec("A5_v8_full", "t2", 0.75)]
        res1 = paired_task_cluster_bootstrap(a_ok, b_ok, manifest=manifest, iters=300, seed=42)
        res2 = paired_task_cluster_bootstrap(list(reversed(a_ok)), list(reversed(b_ok)), manifest=manifest, iters=300, seed=42)
        self.assertEqual(res1, res2)


if __name__ == "__main__":
    unittest.main()
