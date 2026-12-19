"""R2 P0-3 regression tests: dynamic conformance zero-evidence, timeout, missing & native gate."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from concplan.code_verify import dynamic
from concplan.code_verify.verifier import StaticVerificationReport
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
            raise unittest.SkipTest("concir-backend binary required")

    def _run_mechanical_mock(self, *, traces, native_runs=1, miri_seeds=0, **extra):
        class MockPass:
            def verify(self, **_kw):
                return StaticVerificationReport(status="pass", plugin="mock_static", checks={"mock": True})

        with tempfile.TemporaryDirectory() as td, mock.patch("concplan.pipeline.e2e.collect_traces", return_value=traces):
            return run_e2e_pipeline(
                requirements="G1: deadlock_free across lock_a and lock_b. G2: w1 completes.",
                contract=_sample_intent_json(workers=2)["contract"],
                client=ConcirClient(self.binary, workdir=Path(td) / "calls"),
                cir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "2", "h_w2": "2"})}]),
                out_dir=Path(td) / "run",
                run_dynamic_conform=True,
                codegen_mode="mechanical",
                max_escalations=0,
                native_runs=native_runs,
                miri_seeds=miri_seeds,
                static_verifier=MockPass(),
                **extra,
            )

    def test_mock_collector_empty_timeout_missing_corrupt_partial_and_violation_cannot_pass(self) -> None:
        """[PROVENANCE: mock_collector] Zero or incomplete dynamic evidence must never report verified/pass."""
        res_empty = self._run_mechanical_mock(traces=[])
        self.assertNotEqual(res_empty.status, "verified", res_empty)
        self.assertNotEqual(res_empty.dynamic_conformance_status, "pass", res_empty)

        res_timeout = self._run_mechanical_mock(traces=[dynamic.TraceRun("native", 0, None, True, None, 11)])
        self.assertNotEqual(res_timeout.status, "verified", res_timeout)
        self.assertEqual(res_timeout.dynamic_report["timeout"], 1)

        res_missing = self._run_mechanical_mock(traces=[dynamic.TraceRun("native", 0, None, False, 1, 1)])
        self.assertNotEqual(res_missing.status, "verified", res_missing)
        self.assertEqual(res_missing.dynamic_report["missing"], 1)

        with tempfile.TemporaryDirectory() as td:
            bad_trace = Path(td) / "corrupt.jsonl"
            bad_trace.write_text("{not_valid_json\n", encoding="utf-8")
            res_corrupt = self._run_mechanical_mock(traces=[dynamic.TraceRun("native", 0, str(bad_trace), False, 0, 1)])
            self.assertNotEqual(res_corrupt.status, "verified", res_corrupt)
            self.assertGreater(res_corrupt.dynamic_report["parse_or_tool_error"], 0)

        # Violation mixed with one conformant trace MUST fail immediately.
        with tempfile.TemporaryDirectory() as td:
            t0 = Path(td) / "t0.jsonl"
            t1 = Path(td) / "t1.jsonl"
            t0.write_text("", encoding="utf-8")
            t1.write_text("", encoding="utf-8")
            tr_list = [
                dynamic.TraceRun("native", 0, str(t0), False, 0, 1),
                dynamic.TraceRun("native", 1, str(t1), False, 0, 1),
            ]

            def _fake_conform(_prog, tp):
                if str(tp).endswith("t0.jsonl"):
                    return {"status": "conformant", "coverage": {"sids_seen": 9, "sids_total": 9}}
                return {"status": "violation", "event_index": 2}

            agg = dynamic.conform_all(
                Path(td) / "p.json",
                tr_list,
                conform_runner=_fake_conform,
                planned_native_runs=2,
                requested=True,
                required=True,
            )
            self.assertEqual(agg["verdict"], "fail")
            self.assertFalse(agg["passed"])
            self.assertEqual(agg["conformant"], 1)
            self.assertEqual(agg["violation"], 1)

            # Partial timeout mixed with conformant run under strict default policy -> incomplete (not pass).
            agg_partial = dynamic.conform_all(
                Path(td) / "p.json",
                [
                    dynamic.TraceRun("native", 0, str(t0), False, 0, 1),
                    dynamic.TraceRun("native", 1, None, True, None, 10),
                ],
                conform_runner=_fake_conform,
                planned_native_runs=2,
                requested=True,
                required=True,
            )
            self.assertEqual(agg_partial["verdict"], "incomplete")
            self.assertFalse(agg_partial["passed"])

    def test_native_real_mechanical_two_runs_pass_while_zero_runs_rejected(self) -> None:
        """[PROVENANCE: real_native_execution] Real mechanical crate: 2 runs pass (finite only); 0 runs rejected."""
        def _run_native(n_runs: int):
            with tempfile.TemporaryDirectory() as td:
                return run_e2e_pipeline(
                    requirements="G1: deadlock_free across lock_a and lock_b. G2: w1 completes.",
                    contract=_sample_intent_json(workers=2)["contract"],
                    client=ConcirClient(self.binary, workdir=Path(td) / "calls"),
                    cir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                    hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "2", "h_w2": "2"})}]),
                    out_dir=Path(td) / "run",
                    run_dynamic_conform=True,
                    native_runs=n_runs,
                    miri_seeds=0,
                    codegen_mode="mechanical",
                    max_escalations=0,
                )

        ok = _run_native(2)
        self.assertEqual(ok.status, "verified", f"{ok.error} / {ok.dynamic_report}")
        self.assertEqual(ok.dynamic_conformance_status, "pass")
        self.assertEqual(ok.dynamic_report["conformant"], 2)
        self.assertTrue(ok.dynamic_report.get("bounded_finite_traces_only"))

        zero = _run_native(0)
        self.assertNotEqual(zero.status, "verified", zero)
        self.assertEqual(zero.dynamic_conformance_status, "invalid_config")

    def test_static_only_mode_and_anchor_required_dynamic_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Static-only requested (run_dynamic_conform=False) stays valid static verification.
            res_static = run_e2e_pipeline(
                requirements="G1: deadlock_free across lock_a and lock_b. G2: w1 completes.",
                contract=_sample_intent_json(workers=2)["contract"],
                client=ConcirClient(self.binary, workdir=Path(td) / "calls"),
                cir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "2", "h_w2": "2"})}]),
                out_dir=Path(td) / "run_static",
                run_dynamic_conform=False,
                codegen_mode="mechanical",
                max_escalations=0,
            )
            self.assertEqual(res_static.status, "verified", res_static.error)
            self.assertEqual(res_static.dynamic_conformance_status, "not_requested")


if __name__ == "__main__":
    unittest.main()
