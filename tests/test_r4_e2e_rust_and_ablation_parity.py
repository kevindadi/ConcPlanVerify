"""R4 P0-4 regression tests: honest abort handling, A5..A8 parity, approval_source, and real offline E2E Rust comparison."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_concir_backend, find_spn
from concplan.eval.frozen_evaluator import FrozenEvaluationSpec, FrozenEvaluator, GeneratorTaskInput
from concplan.eval.offline_runner import (
    _execute_controlled_arm,
    _task_fixtures,
    run_channel_rust_boundary_probe,
    run_offline_e2e_rust_comparison,
    run_rust_common_eval_matrix,
)
from concplan.pipeline.e2e import run_e2e_pipeline


class TestR4E2ERustAndAblationParity(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        binary = find_concir_backend()
        if binary is None:
            raise unittest.SkipTest("concir-backend binary unavailable")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.client = ConcirClient(binary, workdir=Path(cls._tmp.name) / "calls")
        cls.spn = find_spn()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_abort_before_any_candidate_never_guesses_rf(self) -> None:
        task = _task_fixtures()[0]
        eval_spec = FrozenEvaluationSpec(
            task_id=task["task_id"],
            frozen_contract=task["frozen_contract"],
            requirements_clauses=task["clauses"],
        )
        gen = GeneratorTaskInput(
            task_id=task["task_id"],
            requirements_text=task["nl_spec"],
            budget_cap={},
            allowed_feedback_channels=[],
            tool_version="v8-r4",
            prompt_transform_version="p1",
        )
        ev = FrozenEvaluator()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Fail before call 1 (0 calls made) across both same_outcome and full_fails -> NO candidate!
            for scen in ("same_outcome", "full_fails"):
                cand, acc, cons, note = _execute_controlled_arm(
                    arm_id="A5_v8_full",
                    task=task,
                    scenario=scen,
                    client=self.client,
                    work_dir=root / f"abort0_{scen}",
                    fail_before_call=1,
                )
                self.assertIsNone(cand)
                self.assertFalse(acc)
                self.assertEqual(cons["calls"], 0)
                self.assertIsNone(cons["candidate_sha256"])
                rec = ev.evaluate_cir_candidate(
                    arm_id="A5_v8_full",
                    model_id="offline_scripted_fixture",
                    gen_input=gen,
                    eval_spec=eval_spec,
                    candidate_cir=cand,
                    method_accepted=acc,
                    actual_consumption=cons,
                    client=self.client,
                    tool_version="v8-r4",
                )
                self.assertFalse(rec["emitted_candidate"])
                self.assertIsNone(rec["candidate_clause_rf"])
                self.assertEqual(rec["delivery_lower_bound"], 0.0)

            # 2. Parse error before any valid SCIR (fail before attempt 2 SCIR call=3) -> NO valid candidate!
            cand_p, acc_p, cons_p, _ = _execute_controlled_arm(
                arm_id="A5_v8_full",
                task=task,
                scenario="full_fails",
                client=self.client,
                work_dir=root / "parse_err",
                corrupt_scir_attempts={1},
                fail_before_call=3,
            )
            self.assertIsNone(cand_p)
            self.assertFalse(acc_p)
            self.assertTrue(len(cons_p["parse_errors"]) >= 1)

            # 3. Abort AFTER a valid SCIR candidate was emitted -> preserves that exact candidate only.
            cand_v, acc_v, cons_v, _ = _execute_controlled_arm(
                arm_id="A5_v8_full",
                task=task,
                scenario="full_fails",
                client=self.client,
                work_dir=root / "abort_after_scir",
                fail_before_call=3,
            )
            self.assertIsNotNone(cand_v)
            self.assertFalse(acc_v)
            self.assertIsNotNone(cons_v["candidate_sha256"])

            # 4. Retry exhaustion -> preserves last emitted candidate, method_accepted=False.
            cand_e, acc_e, cons_e, note_e = _execute_controlled_arm(
                arm_id="A5_v8_full",
                task=task,
                scenario="full_fails",
                client=self.client,
                work_dir=root / "exhaust",
            )
            self.assertIsNotNone(cand_e)
            self.assertFalse(acc_e)
            self.assertEqual(note_e, "aborted_failed")

    def test_a6_uses_create_plan_skip_explore_and_a7_never_produces_production_approval(self) -> None:
        task = _task_fixtures()[0]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cand6, acc6, cons6, note6 = _execute_controlled_arm(
                arm_id="A6_v8_no_explore",
                task=task,
                scenario="same_outcome",
                client=self.client,
                work_dir=root / "a6",
            )
            self.assertIsNotNone(cand6)
            self.assertTrue(acc6)
            self.assertEqual(note6, "check_only:CHECK_ONLY_NO_EXPLORE")
            self.assertFalse(cons6["production_approved"])
            self.assertTrue(any(c["stage"] == "blueprint" for c in cons6["feedback_log"]))

            # Prove A6 shares create_plan's multi-round SCIR retry loop (attempt 1 parse error -> attempt 2 pass).
            cand6_r, acc6_r, cons6_r, note6_r = _execute_controlled_arm(
                arm_id="A6_v8_no_explore",
                task=task,
                scenario="same_outcome",
                client=self.client,
                work_dir=root / "a6_retry",
                corrupt_scir_attempts={1},
            )
            self.assertIsNotNone(cand6_r)
            self.assertTrue(acc6_r)
            self.assertEqual(note6_r, "check_only:CHECK_ONLY_NO_EXPLORE")
            scir_stages = [(c["stage"], c["attempt"], c["had_feedback"]) for c in cons6_r["feedback_log"] if c["stage"] == "scir"]
            self.assertEqual(scir_stages, [("scir", 1, False), ("scir", 2, True)])

            cand7, acc7, cons7, note7 = _execute_controlled_arm(
                arm_id="A7_v8_no_req_preservation",
                task=task,
                scenario="gates_trigger",
                client=self.client,
                work_dir=root / "a7",
            )
            self.assertIsNotNone(cand7)
            self.assertFalse(acc7)
            self.assertFalse(cons7["production_approved"])
            self.assertIsNone(cons7["approval_source"])

    def test_e2e_nl_first_does_not_record_user_explicit_approval(self) -> None:
        import json
        from concplan.eval.offline_runner import _ControlledFeedbackProvider, _ScriptedHoleProvider

        task = _task_fixtures()[0]
        prov = _ControlledFeedbackProvider(task=task, scenario="same_outcome")
        hole_prov = _ScriptedHoleProvider(["fn_main_w1", "fn_main_w2"])
        with tempfile.TemporaryDirectory() as td:
            res = run_e2e_pipeline(
                nl_spec=task["nl_spec"],
                client=self.client,
                intent_provider=prov,
                scir_provider=prov,
                repair_provider=prov,
                blueprint_provider=prov,
                hole_provider=hole_prov,
                out_dir=Path(td),
                enable_deterministic_repair=False,
                codegen_mode="anchor",
                taskwise=False,
            )
            plan_json = json.loads((Path(res.plan_dir) / "plan_bundle.json").read_text(encoding="utf-8"))
            self.assertNotEqual(plan_json.get("approval_source"), "user_explicit")
            self.assertIn(plan_json.get("approval_source"), {"automated_preserving", "automated_e2e"})

    def test_real_offline_e2e_rust_comparison_and_channel_boundary(self) -> None:
        if self.spn is None:
            self.skipTest("spn binary unavailable")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Legacy invariance matrix explicitly tagged as unit check.
            inv = run_rust_common_eval_matrix(
                client=self.client,
                spn_binary=self.spn,
                out_dir=root / "inv",
            )
            self.assertEqual(inv["purpose"], "arm_label_and_acceptance_invariance_unit_check")
            self.assertFalse(inv["is_end_to_end_generation_comparison"])
            self.assertTrue(inv["arm_invariance_verified"])

            # Real offline E2E Rust comparison (A0 NL->Rust vs A5 NL->Plan->Codegen->SPN->Rust).
            cmp_out = run_offline_e2e_rust_comparison(
                client=self.client,
                spn_binary=self.spn,
                out_dir=root / "e2e_cmp",
            )
            self.assertFalse(cmp_out["is_real_model_experiment"])
            abba = cmp_out["regimes"]["initial_abba_defect"]
            # ABBA deadlock fails both G1 (deadlock_free) and G2 (AG EF w1 completed) -> RF=0.5.
            self.assertEqual(abba["A0_direct_gen"]["clause_statuses"]["G1"], "fail")
            self.assertEqual(abba["A0_direct_gen"]["clause_statuses"]["G2"], "fail")
            self.assertEqual(abba["A0_direct_gen"]["rf"], 0.5)
            self.assertEqual(abba["A5_v8_full"]["rf"], 1.0)
            self.assertEqual(
                abba["A5_v8_full"]["clause_statuses"],
                {"G1": "pass", "G2": "pass", "G3": "pass", "G4": "pass"},
            )
            self.assertNotEqual(abba["A5_v8_full"]["approval_source"], "user_explicit")

            clean = cmp_out["regimes"]["clean_initial_draft"]
            self.assertEqual(clean["A0_direct_gen"]["rf"], 1.0)
            self.assertEqual(clean["A5_v8_full"]["rf"], 1.0)

            # Channel Rust extraction boundary probe.
            ch = run_channel_rust_boundary_probe(
                client=self.client,
                spn_binary=self.spn,
                out_dir=root / "ch_bound",
            )
            self.assertEqual(ch["cir_trace_r3_action_sequence"]["rf"], 1.0)
            self.assertEqual(ch["cir_trace_r4_channel_delivery"]["clause_statuses"]["G3"], "unsupported")
            self.assertEqual(ch["cir_trace_r4_channel_delivery"]["clause_evaluation"]["total_clauses"], 3)
            self.assertAlmostEqual(ch["cir_trace_r4_channel_delivery"]["rf"], 0.6667, places=3)


if __name__ == "__main__":
    unittest.main()
