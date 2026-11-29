"""Live DeepSeek E2E test exercising Plan -> Revise -> Approve -> Build on `examples/account_transfer/spec.md`."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.core.env import load_dotenv
from concplan.core.toolchain import find_concir_backend, find_spn
from concplan.pipeline.e2e import build_approved_plan
from concplan.pipeline.examples import load_example
from concplan.planning import create_plan, revise_plan, validate_plan_markdown
from tests._helpers import REPO


class LiveDeepSeekPlanModeTests(unittest.TestCase):
    def test_live_deepseek_plan_revise_and_build_account_transfer(self):
        load_dotenv(REPO / ".env")
        if not (os.environ.get("DEEPSEEK_API_KEY") or os.environ.get("DEEPSEEK_APIKEY")):
            self.skipTest("DEEPSEEK_API_KEY / DEEPSEEK_APIKEY not set in environment or .env")
        concir_bin = find_concir_backend()
        spn_bin = find_spn()
        if concir_bin is None or spn_bin is None:
            self.skipTest("concir-backend or spn binary not found")

        ex = load_example("account_transfer")
        spec_text = ex.load_spec_text()

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = ConcirClient(concir_bin, workdir=root / "backend-calls", timeout=120.0)

            plan_dir = root / "plan"
            plan = create_plan(spec_text, client=client, out_dir=plan_dir)
            self.assertTrue(plan.proof_summary.complete, plan.proof_summary.as_dict())
            self.assertEqual(plan.proof_summary.status.upper(), "PASS")
            self.assertGreaterEqual(len(plan.intent.assumptions), 2)
            self.assertGreaterEqual(len(plan.intent.goals), 2)
            self.assertEqual(validate_plan_markdown(plan.plan_md), [])

            plan_trace_file = plan_dir / "llm_trace" / "trace_summary.json"
            self.assertTrue(plan_trace_file.is_file())
            plan_trace = json.loads(plan_trace_file.read_text(encoding="utf-8"))
            self.assertGreaterEqual(plan_trace["total_calls"], 3)
            self.assertGreater(plan_trace["total_input_tokens"], 0)

            rev_dir = root / "plan-revised"
            revised = revise_plan(
                plan,
                "Keep 2 transfer workers and strict lock ordering, and explicitly note audit logging in sequential holes.",
                client=client,
                out_dir=rev_dir,
                approve=True,
            )
            self.assertTrue(revised.approved)
            self.assertTrue(revised.proof_summary.complete, revised.proof_summary.as_dict())
            self.assertEqual(revised.proof_summary.status.upper(), "PASS")
            self.assertEqual(len(revised.revision_history), 1)

            build_dir = root / "build"
            build_res = build_approved_plan(
                revised,
                client=client,
                out_dir=build_dir,
                codegen_mode="anchor",
            )
            self.assertEqual(build_res.status, "verified", build_res.error)
            self.assertIsNotNone(build_res.static_report)
            self.assertEqual(build_res.static_report.get("status"), "pass")
            build_trace_file = Path(build_res.out_dir) / "llm_trace" / "trace_summary.json"
            self.assertTrue(build_trace_file.is_file())
