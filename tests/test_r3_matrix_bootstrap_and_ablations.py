"""R3 P0-4 & P1 regression tests: strict matrix comparability, pairing, importer & controlled ablations."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_spn
from concplan.eval.experiment_matrix import (
    ARMS_BY_ID,
    enumerate_experiment_matrix,
    import_external_agent_artifact,
    paired_task_cluster_bootstrap,
    validate_matrix_fairness,
)
from concplan.eval.frozen_evaluator import EVALUATOR_VERSION
from concplan.eval.offline_runner import run_ablation_scenarios, run_rust_common_eval_matrix
from tests._helpers import real_binary


def _sample_control_flow_matrix() -> tuple[dict, list[dict]]:
    arms = (
        "A0_direct_gen",
        "A5_v8_full",
        "A6_v8_no_explore",
        "A7_v8_no_req_preservation",
        "A8_v8_no_localization",
    )
    tasks = ("task_lock_order", "task_channel_handshake")
    contract_hashes = {
        "task_lock_order": "1" * 64,
        "task_channel_handshake": "2" * 64,
    }
    catalog = {
        "catalog_id": "synthetic_control_flow_catalog",
        "tasks": [{"task_id": tid} for tid in tasks],
    }
    manifest = enumerate_experiment_matrix(
        catalog=catalog,
        models=("offline_scripted_fixture",),
        arms=arms,
        reps=1,
        task_protocols={tid: {"contract_sha256": h} for tid, h in contract_hashes.items()},
    )
    records: list[dict] = []
    for tid in tasks:
        for arm_id in arms:
            records.append(
                {
                    "task_id": tid,
                    "arm_id": arm_id,
                    "model_id": "offline_scripted_fixture",
                    "rep": 0,
                    "data_source_kind": "offline_control_flow_scripted",
                    "tool_version": "v8",
                    "evaluator_version": EVALUATOR_VERSION,
                    "contract_sha256": contract_hashes[tid],
                    "budget_cap": dict(ARMS_BY_ID[arm_id].budget_policy),
                    "actual_consumption": {"calls": 1, "input_tokens": 0, "output_tokens": 0},
                    "method_accepted": True,
                    "emitted_candidate": True,
                    "evaluator_status": "pass" if arm_id == "A5_v8_full" else "fail",
                    "evaluable": True,
                    "complete": True,
                    "rf_all_contribution": 1.0 if arm_id == "A5_v8_full" else 0.0,
                }
            )
    return manifest, records


class R3MatrixBootstrapAndAblationsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concir-backend binary required")
        cls.spn_bin = find_spn()

    def test_fairness_catches_all_seven_mutations_and_external_importer_enforces_provenance(self) -> None:
        manifest, original = _sample_control_flow_matrix()

        self.assertTrue(validate_matrix_fairness(original, manifest=manifest)["comparable"])

        for label in ("rep", "model", "plus", "unexecuted", "no_hash", "overspend", "mixed_source"):
            mutated = copy.deepcopy(original)
            if label == "rep":
                mutated[0]["rep"] = 888
            elif label == "model":
                mutated[0]["model_id"] = "other_model"
            elif label == "plus":
                mutated.append({**mutated[0], "rep": 777})
            elif label == "unexecuted":
                mutated[0]["evaluator_status"] = "not_executed"
                mutated[0]["rf_all_contribution"] = None
            elif label == "no_hash":
                for r in mutated:
                    r.pop("contract_sha256", None)
            elif label == "overspend":
                mutated[0]["actual_consumption"]["calls"] = 999
            elif label == "mixed_source":
                mutated[0]["data_source_kind"] = "other_source"

            chk = validate_matrix_fairness(mutated, manifest=manifest)
            self.assertFalse(chk["comparable"], f"{label} unexpectedly comparable: {chk}")

        # Stratified subset check stays available even when overall manifest has unexecuted arm.
        mut_unexec = copy.deepcopy(original)
        mut_unexec = [r for r in mut_unexec if r["arm_id"] != "A8_v8_no_localization"] + [
            {**r, "evaluator_status": "not_executed", "rf_all_contribution": None}
            for r in mut_unexec
            if r["arm_id"] == "A8_v8_no_localization"
        ]
        chk_sub = validate_matrix_fairness(mut_unexec, manifest=manifest)
        self.assertFalse(chk_sub["comparable"])
        self.assertFalse(chk_sub["all_executed"])
        self.assertIn("stratified_comparable_subsets", chk_sub)

        # Importer must reject missing task_id / provenance / digest / non-crate garbage text.
        with tempfile.TemporaryDirectory() as td:
            p_garbage = Path(td) / "agent.json"
            p_garbage.write_text(
                json.dumps(
                    {
                        "schema": "concir-external-agent-artifact/1",
                        "candidate_rust_files": {"x": "not a crate"},
                    }
                ),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                import_external_agent_artifact(p_garbage, task_id="requested")

    def test_paired_bootstrap_enforces_exact_key_pairing_and_blocks_scripted_demo_inference(self) -> None:
        base_a = [
            {
                "task_id": "t1",
                "arm_id": "A0_direct_gen",
                "model_id": "m1",
                "rep": 0,
                "evaluator_version": "e_r3",
                "contract_sha256": "c1",
                "data_source_kind": "live_eval",
                "evaluator_status": "fail",
                "rf_all_contribution": 0.0,
            },
            {
                "task_id": "t2",
                "arm_id": "A0_direct_gen",
                "model_id": "m1",
                "rep": 0,
                "evaluator_version": "e_r3",
                "contract_sha256": "c2",
                "data_source_kind": "live_eval",
                "evaluator_status": "fail",
                "rf_all_contribution": 0.0,
            },
        ]
        # Disjoint model_id & rep -> n_valid_pairs MUST be 0!
        disjoint_b = [{**r, "arm_id": "A5_v8_full", "model_id": "different", "rep": 888, "rf_all_contribution": 1.0} for r in base_a]
        res_disjoint = paired_task_cluster_bootstrap(base_a, disjoint_b, iters=50)
        self.assertEqual(res_disjoint["n_valid_pairs"], 0, res_disjoint)
        self.assertFalse(res_disjoint["estimable"])
        self.assertIsNone(res_disjoint["mean_delta"])

        # Cross evaluator version -> n_valid_pairs == 0.
        cross_ver_b = [{**r, "arm_id": "A5_v8_full", "evaluator_version": "other", "rf_all_contribution": 1.0} for r in base_a]
        self.assertEqual(paired_task_cluster_bootstrap(base_a, cross_ver_b, iters=50)["n_valid_pairs"], 0)

        # Scripted demo blocks inferential claims cleanly while preserving descriptive mean_delta.
        scripted_a = [{**r, "data_source_kind": "offline_control_flow_scripted"} for r in base_a]
        scripted_b = [{**r, "arm_id": "A5_v8_full", "data_source_kind": "offline_control_flow_scripted", "rf_all_contribution": 1.0} for r in base_a]
        res_scripted = paired_task_cluster_bootstrap(scripted_a, scripted_b, iters=200)
        self.assertEqual(res_scripted["n_valid_pairs"], 2)
        self.assertEqual(res_scripted["mean_delta"], 1.0)
        self.assertFalse(res_scripted["inferential_valid"])
        self.assertIsNone(res_scripted["ci95"])
        self.assertFalse(res_scripted["excludes_zero"])

        # Matched live records with hand-verifiable deltas (+0.5 and -0.5 -> mean 0.0, unbalanced reps averaged per task).
        live_a = [
            {**base_a[0], "rep": 0, "rf_all_contribution": 0.2},
            {**base_a[0], "rep": 1, "rf_all_contribution": 0.2},
            {**base_a[1], "rep": 0, "rf_all_contribution": 0.8},
        ]
        live_b = [
            {**base_a[1], "arm_id": "A5_v8_full", "rep": 0, "rf_all_contribution": 0.3},  # reversed order
            {**base_a[0], "arm_id": "A5_v8_full", "rep": 0, "rf_all_contribution": 0.7},
            {**base_a[0], "arm_id": "A5_v8_full", "rep": 1, "rf_all_contribution": 0.7},
            {**base_a[0], "arm_id": "A5_v8_full", "rep": 2, "rf_all_contribution": 1.0},  # unpaired rep ignored
        ]
        res_live = paired_task_cluster_bootstrap(live_a, live_b, iters=300, seed=7)
        self.assertEqual(res_live["n_task_clusters"], 2)
        self.assertTrue(res_live["inferential_valid"])
        self.assertAlmostEqual(res_live["mean_delta"], 0.0, places=4)

    def test_p1_controlled_ablation_scenarios_and_common_rust_matrix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cl = ConcirClient(self.binary, workdir=root / "calls")

            ab = run_ablation_scenarios(client=cl, out_dir=root / "ablations")
            sc = ab["scenarios"]
            self.assertEqual(set(sc.keys()), {"same_outcome", "full_fails", "unlocalized_recovers", "gates_trigger"})
            # same_outcome: A5..A8 share clean initial draft -> identical clause scores, 1 call recorded dynamically.
            self.assertEqual(sc["same_outcome"]["arms"]["A5_v8_full"]["candidate_clause_rf"], 1.0)
            self.assertEqual(sc["same_outcome"]["arms"]["A8_v8_no_localization"]["candidate_clause_rf"], 1.0)
            # full_fails: unrepairable initial/retry sequence -> A5 fails cleanly rather than hardcoded pass.
            self.assertEqual(sc["full_fails"]["arms"]["A5_v8_full"]["evaluator_status"], "fail")
            # unlocalized_recovers: A8 strips localization hints yet keeps same budget & recovers cleanly.
            self.assertEqual(sc["unlocalized_recovers"]["arms"]["A8_v8_no_localization"]["evaluator_status"], "pass")
            # gates_trigger: A5 repairs & passes; A6 skips explore -> buggy accepted; A7 drops clause -> internal pass, frozen fail; A8 aborts without localization hints.
            gt = sc["gates_trigger"]["arms"]
            self.assertEqual(gt["A5_v8_full"]["evaluator_status"], "pass")
            self.assertEqual(gt["A6_v8_no_explore"]["evaluator_status"], "fail")
            self.assertEqual(gt["A7_v8_no_req_preservation"]["evaluator_status"], "fail")
            self.assertFalse(gt["A7_v8_no_req_preservation"]["method_accepted"])
            self.assertEqual(gt["A8_v8_no_localization"]["evaluator_status"], "fail")
            for arm_id, rec in gt.items():
                self.assertIn("gen_input_sha256", rec)
                self.assertGreaterEqual(rec["actual_consumption"]["calls"], 1)

            # P1 common Rust post-hoc evaluation matrix across A0 (Rust-only) and A5 (Anchor Rust).
            if self.spn_bin is not None:
                rm = run_rust_common_eval_matrix(client=cl, spn_binary=self.spn_bin, out_dir=root / "rust_matrix")
                recs = {(r["arm_id"], r["variant"]): r for r in rm["records"]}
                self.assertEqual(recs[("A0_direct_gen", "joint_positive")]["rf"], 1.0)
                self.assertEqual(recs[("A5_v8_full", "joint_positive")]["rf"], 1.0)
                self.assertEqual(recs[("A0_direct_gen", "early_release")]["rf"], 0.5)
                self.assertEqual(recs[("A5_v8_full", "early_release")]["rf"], 0.5)
                # Identical Rust artifact under swapped arm metadata produces identical candidate clause verdicts.
                self.assertTrue(rm["arm_invariance_verified"])


if __name__ == "__main__":
    unittest.main()
