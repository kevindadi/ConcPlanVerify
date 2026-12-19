"""R1 tests for sanitized historical audit and reconciliation (Section 4)."""

from __future__ import annotations

import csv
import json
import re
import tempfile
import unittest
from pathlib import Path

from concplan.eval.historical_audit import export_historical_audit_files, run_historical_audit


_FORBIDDEN_LEAK_PATTERNS = (
    re.compile(r"/Users/"),
    re.compile(r"/home/"),
    re.compile(r"[A-Za-z]:\\\\"),
    re.compile(r"[A-Za-z]:/"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
    re.compile(r"DEEPSEEK_API_KEY"),
    re.compile(r"OPENAI_API_KEY"),
)


class R1HistoricalAuditTest(unittest.TestCase):
    def test_independent_audit_matches_v28_v29_and_ablation_and_is_sanitized(self):
        audit = run_historical_audit()
        self.assertTrue(audit["all_identity_checks_ok"], audit)
        self.assertTrue(audit["all_reconciliations_ok"], audit)
        self.assertEqual(audit["expected_task_count"], 24)
        self.assertEqual(audit["data_source_kind"], "historical_git_snapshot")

        # 1. Verify v28 factual accepted / delivered_unevaluable counts from independent recomputation.
        v28 = audit["batches"]["strong-link-v28"]["model_arm_audit"]
        self.assertEqual(v28["gpt-6-luna/G0_direct"]["planned"], 24)
        self.assertEqual(v28["gpt-6-luna/G0_direct"]["accepted_delivered"], 23)
        self.assertEqual(v28["gpt-6-luna/G1_self_iter"]["accepted_delivered"], 24)
        self.assertEqual(v28["gpt-6-luna/G2_tools_iter"]["accepted_delivered"], 24)
        self.assertEqual(v28["gpt-6-luna/G2_tools_iter"]["delivered_unevaluable"], 1)
        self.assertEqual(
            v28["gpt-6-luna/G2_tools_iter"]["delivered_unevaluable_tasks"],
            ["structure/scope_bound_k_workers"],
        )
        self.assertEqual(v28["gpt-6-luna/G3_concir"]["accepted_delivered"], 13)

        self.assertEqual(v28["glm-5.3-flash/G0_direct"]["accepted_delivered"], 20)
        self.assertEqual(v28["glm-5.3-flash/G1_self_iter"]["accepted_delivered"], 21)
        self.assertEqual(v28["glm-5.3-flash/G2_tools_iter"]["accepted_delivered"], 19)
        self.assertEqual(v28["glm-5.3-flash/G2_tools_iter"]["delivered_unevaluable"], 1)
        self.assertEqual(
            v28["glm-5.3-flash/G2_tools_iter"]["delivered_unevaluable_tasks"],
            ["structure/scope_worker_abba"],
        )
        self.assertEqual(v28["glm-5.3-flash/G3_concir"]["accepted_delivered"], 9)

        # 2. Verify v29-online counts and strict separation from v28 G3.
        v29_online = audit["batches"]["strong-link-v29-online"]["model_arm_audit"]
        self.assertEqual(v29_online["gpt-6-luna/G3_concir"]["accepted_delivered"], 20)
        self.assertEqual(v29_online["glm-5.3-flash/G3_concir"]["accepted_delivered"], 18)

        sep = audit["v28_vs_v29_g3_separation"]
        self.assertFalse(sep["same_version_comparable"])
        self.assertNotEqual(
            sep["v28_g3"]["tool_version"],
            sep["v29_online_g3"]["tool_version"],
        )

        # 3. Verify RF_all * |J| == RF_acc * |A| and |A| <= delivered <= |J| on every group.
        for batch in audit["batches"].values():
            self.assertEqual(batch["duplicate_keys"], [])
            for key, m in batch["model_arm_audit"].items():
                self.assertTrue(m["cardinality_ok"], (batch["batch_id"], key, m))
                self.assertTrue(m["identity_check_passed"], (batch["batch_id"], key, m))
                self.assertTrue(m["matches_original_model_arm"], (batch["batch_id"], key, m["reconciliation_diffs"]))

        # 4. Verify 4-config ablation bootstrap retains CIs containing zero & negative/reverse deltas.
        ab = audit["ablation_audit"]
        self.assertTrue(ab["matches_declared_ablation_deltas"], ab["reconciliation_diffs"])
        for comp_key, comp in ab["comparisons"].items():
            boot_all = comp["all_planned_tasks"]
            self.assertEqual(boot_all["n_tasks"], 24, comp_key)
            self.assertFalse(boot_all["excludes_zero"], comp_key)
            self.assertTrue(comp["preserves_null_or_negative_result"])
            self.assertGreater(comp["common_evaluable_tasks"]["n_tasks"], 0, comp_key)

        self.assertGreater(
            ab["comparisons"]["gpt-6-luna/without_goal_gate_vs_full"]["all_planned_tasks"]["mean_delta"],
            0.0,
        )
        self.assertGreater(
            ab["comparisons"]["glm-5.3-flash/without_goal_gate_vs_full"]["all_planned_tasks"]["mean_delta"],
            0.0,
        )

        # 5. Verify score.py metric reconciliation notes are captured even when origin/artifact-anonymous is absent.
        score_rec = audit["score_py_reconciliation"]
        self.assertGreaterEqual(len(score_rec["definition_differences"]), 3)
        if score_rec["snapshot_available"]:
            self.assertTrue(score_rec["score_py_has_rf_all_unknown_null_and_lower_bound"])
        else:
            self.assertIsNotNone(score_rec["error"])

        # 6. Export JSON + CSV and assert zero private path or secret leaks.
        with tempfile.TemporaryDirectory() as tmp:
            paths = export_historical_audit_files(tmp)
            json_text = Path(paths["json"]).read_text(encoding="utf-8")
            csv_text = Path(paths["csv"]).read_text(encoding="utf-8")
            for pat in _FORBIDDEN_LEAK_PATTERNS:
                self.assertIsNone(pat.search(json_text), f"forbidden pattern {pat.pattern} in audit JSON")
                self.assertIsNone(pat.search(csv_text), f"forbidden pattern {pat.pattern} in audit CSV")
            with Path(paths["csv"]).open("r", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            self.assertGreaterEqual(len(rows), 18)


if __name__ == "__main__":
    unittest.main()
