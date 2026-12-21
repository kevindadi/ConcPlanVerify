"""Dynamic conformance aggregator unit tests and retired mechanical-mode placeholder checks."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.code_verify import dynamic
from concplan.core.concir_client import ConcirClient
from concplan.core.providers import ScriptedProvider
from concplan.pipeline.e2e import run_e2e_pipeline
from tests._helpers import real_binary
from tests.test_planning_workflow import _sample_intent_json, _sample_scir


class R2DynamicConformanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concverify binary required")

    def test_conform_all_violation_partial_timeout_duplicate_and_nonzero_exit_cannot_pass(self) -> None:
        """Incomplete, corrupted, duplicate, wrong-kind, or violating traces never pass."""
        with tempfile.TemporaryDirectory() as td:
            t0 = Path(td) / "t0.jsonl"
            t1 = Path(td) / "t1.jsonl"
            t0.write_text('{"sid":"s1"}\n', encoding="utf-8")
            t1.write_text('{"sid":"s1"}\n', encoding="utf-8")
            tr0 = dynamic.TraceRun("native", 0, str(t0), False, 0, 1)
            tr1 = dynamic.TraceRun("native", 1, str(t1), False, 0, 1)

            def _fake_conform(_prog, tp):
                if str(tp).endswith("t0.jsonl"):
                    return {"status": "conformant", "coverage": {"sids_seen": 9, "sids_total": 9}}
                return {"status": "violation", "event_index": 2}

            agg_viol = dynamic.conform_all(
                Path(td) / "p.json",
                [tr0, tr1],
                conform_runner=_fake_conform,
                planned_native_runs=2,
                requested=True,
                required=True,
            )
            self.assertEqual(agg_viol["verdict"], "fail")
            self.assertFalse(agg_viol["passed"])
            self.assertEqual(agg_viol["conformant"], 1)
            self.assertEqual(agg_viol["violation"], 1)

            agg_partial = dynamic.conform_all(
                Path(td) / "p.json",
                [tr0, dynamic.TraceRun("native", 1, None, True, None, 10)],
                conform_runner=_fake_conform,
                planned_native_runs=2,
                requested=True,
                required=True,
            )
            self.assertEqual(agg_partial["verdict"], "incomplete")
            self.assertFalse(agg_partial["passed"])

            agg_dup = dynamic.conform_all(
                Path(td) / "p.json",
                [tr0, tr0],
                conform_runner=_fake_conform,
                planned_native_runs=2,
                requested=True,
                required=True,
            )
            self.assertFalse(agg_dup["passed"])
            self.assertEqual(agg_dup["duplicate_run"], 1)

            agg_kind = dynamic.conform_all(
                Path(td) / "p.json",
                [tr0],
                conform_runner=_fake_conform,
                planned_native_runs=0,
                planned_miri_seeds=1,
            )
            self.assertFalse(agg_kind["passed"])
            self.assertEqual(agg_kind["wrong_kind"], 1)

            agg_exit = dynamic.conform_all(
                Path(td) / "p.json",
                [dynamic.TraceRun("native", 0, str(t0), False, 101, 1)],
                conform_runner=_fake_conform,
                planned_native_runs=1,
            )
            self.assertFalse(agg_exit["passed"])
            self.assertEqual(agg_exit["nonzero_exit"], 1)

    def test_mechanical_codegen_and_conform_return_retired_placeholder_under_concverify(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            res = run_e2e_pipeline(
                requirements="G1: deadlock_free across lock_a and lock_b. G2: w1 completes.",
                contract=_sample_intent_json(workers=2)["contract"],
                client=ConcirClient(self.binary, workdir=root / "calls"),
                cir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "2", "h_w2": "2"})}]),
                out_dir=root / "run_mech",
                run_dynamic_conform=False,
                codegen_mode="mechanical",
                max_escalations=0,
            )
            self.assertEqual(res.status, "tool_error")
            self.assertIn("retired", (res.error or "").lower())


if __name__ == "__main__":
    unittest.main()
