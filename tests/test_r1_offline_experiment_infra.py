"""R1 tests for fair offline experiment infrastructure (Section 5)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_concir_backend
from concplan.eval.benchmark_catalog import (
    load_historical_24_catalog,
    load_v8_examples_catalog,
)
from concplan.eval.experiment_matrix import (
    EVALUATION_ARMS,
    enumerate_experiment_matrix,
    import_external_agent_artifact,
    paired_task_cluster_bootstrap,
    validate_matrix_fairness,
)
from concplan.eval.frozen_evaluator import (
    FrozenEvaluationSpec,
    FrozenEvaluator,
    GeneratorTaskInput,
    assert_generator_isolation,
)


class R1OfflineExperimentInfraTest(unittest.TestCase):
    def test_catalogs_separate_v8_examples_6_from_historical_24(self):
        v8_cat = load_v8_examples_catalog()
        hist_cat = load_historical_24_catalog()

        self.assertEqual(v8_cat["catalog_id"], "v8_examples")
        self.assertEqual(v8_cat["count"], 6)
        self.assertFalse(v8_cat["is_historical_24_reproduction"])

        self.assertEqual(hist_cat["catalog_id"], "historical_24_tasks")
        self.assertEqual(hist_cat["count"], 24)
        self.assertFalse(hist_cat["is_v8_examples"])
        for t in hist_cat["tasks"]:
            self.assertEqual(t["reference_cir_visibility"], "evaluator_only")
            self.assertEqual(t["frozen_contract_visibility"], "evaluator_only")
            self.assertEqual(t["contamination_claim"], "unknown_cannot_claim_contamination_free")

    def test_generator_isolation_and_10_arm_matrix_and_external_importer(self):
        contract = {"name": "c1", "properties": [{"id": "P1", "kind": "deadlock_free"}]}
        eval_spec = FrozenEvaluationSpec(task_id="t1", frozen_contract=contract)

        good_gen = GeneratorTaskInput(
            task_id="t1",
            requirements_text="Implement deadlock-free worker.",
            budget_cap={"max_calls": 4},
            allowed_feedback_channels=["scir_explore"],
            tool_version="v8-r1",
            prompt_transform_version="v8-nl-r1",
        )
        assert_generator_isolation(good_gen, eval_spec)

        # Leaking frozen_contract via field or prompt raises ValueError.
        with self.assertRaises(ValueError):
            assert_generator_isolation({**good_gen.as_dict(), "frozen_contract": contract}, eval_spec)
        leaked_prompt = GeneratorTaskInput(
            task_id="t1",
            requirements_text="Contract: " + json.dumps(contract, sort_keys=True, separators=(",", ":")),
            budget_cap={"max_calls": 4},
            allowed_feedback_channels=[],
            tool_version="v8-r1",
            prompt_transform_version="v8-nl-r1",
        )
        with self.assertRaises(ValueError):
            assert_generator_isolation(leaked_prompt, eval_spec)

        # 10 arms enumerated; all share identical post_hoc_evaluator_version.
        self.assertEqual(len(EVALUATION_ARMS), 10)
        cat = load_v8_examples_catalog()
        matrix = enumerate_experiment_matrix(catalog=cat, models=["m1"], reps=2)
        self.assertEqual(matrix["planned_cells"], 6 * 1 * 10 * 2)
        self.assertEqual({a["post_hoc_evaluator_version"] for a in matrix["arms"]}, {eval_spec.evaluator_version})

        # External agent without artifact stays not_executed; prompt-mock is rejected.
        ext_none = import_external_agent_artifact(None, task_id="t1")
        self.assertEqual(ext_none.status, "not_executed")
        with tempfile.TemporaryDirectory() as tmp:
            mock_path = Path(tmp) / "fake.json"
            mock_path.write_text(
                json.dumps({"schema": "concir-external-agent-artifact/1", "is_single_prompt_mock": True}),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                import_external_agent_artifact(mock_path, task_id="t1")

    def test_fairness_validation_rejects_mismatches_and_bootstrap_clusters_by_task(self):
        base_a = {
            "task_id": "t1",
            "arm_id": "A0",
            "tool_version": "v8-r1",
            "evaluator_version": "e1",
            "budget_cap": {"calls": 1},
            "actual_consumption": {"calls": 1},
            "rf_all_contribution": 0.0,
        }
        base_b = {**base_a, "arm_id": "A5", "rf_all_contribution": 1.0}
        self.assertTrue(validate_matrix_fairness([base_a, base_b])["fair"])

        # Mismatched evaluator or tool version or task set -> rejected.
        self.assertFalse(validate_matrix_fairness([base_a, {**base_b, "evaluator_version": "e2"}])["fair"])
        self.assertFalse(validate_matrix_fairness([base_a, {**base_b, "tool_version": "v7"}])["fair"])
        self.assertFalse(validate_matrix_fairness([base_a, {**base_b, "task_id": "t2"}])["fair"])

        # Cluster bootstrap: duplicating reps for same tasks must keep n_task_clusters == 2.
        recs_a = [{**base_a, "task_id": "t1", "rep": 0}, {**base_a, "task_id": "t1", "rep": 1}, {**base_a, "task_id": "t2", "rep": 0}]
        recs_b = [{**base_b, "task_id": "t1", "rep": 0}, {**base_b, "task_id": "t1", "rep": 1}, {**base_b, "task_id": "t2", "rep": 0}]
        boot = paired_task_cluster_bootstrap(recs_a, recs_b, iters=200, seed=7)
        self.assertEqual(boot["n_task_clusters"], 2)
        self.assertEqual(boot["mean_delta"], 1.0)

    def test_offline_matrix_demo_runs_real_local_backend(self):
        from scripts.run_offline_matrix_demo import run_offline_matrix_demo  # type: ignore

        self.assertIsNotNone(find_concir_backend())
        with tempfile.TemporaryDirectory() as tmp:
            out = run_offline_matrix_demo(tmp)
            self.assertTrue(out["fair"])
            self.assertEqual(out["record_count"], 10)
            res = json.loads(Path(out["results"]).read_text(encoding="utf-8"))
            self.assertFalse(res["is_real_model_experiment"])
            by_arm = {r["arm_id"]: r for r in res["records"]}
            self.assertEqual(by_arm["A5_v8_full"]["evaluator_status"], "pass")
            self.assertEqual(by_arm["A0_direct_gen"]["evaluator_status"], "fail")
            self.assertEqual(by_arm["A9_external_agent"]["evaluator_status"], "not_executed")


if __name__ == "__main__":
    unittest.main()
