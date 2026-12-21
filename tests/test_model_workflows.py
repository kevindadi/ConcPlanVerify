"""Tests for model-level verification runner, triage, and deterministic lock repair."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.model_verify.runner import verify_model_candidate
from concplan.model_verify.triage import triage_verification_failure, try_deterministic_lock_repair
from tests._helpers import REPO, real_binary

ABBA_DIR = REPO / "tests/fixtures/abba_2lock"
ABBA_BUGGY = ABBA_DIR / "buggy.cir.json"
ABBA_CONTRACT = ABBA_DIR / "contract.json"


class ModelTriageAndRepairTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concverify binary not found (set CONCVERIFY_BIN)")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.contract = json.loads(ABBA_CONTRACT.read_text(encoding="utf-8"))

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "_tmp"):
            cls._tmp.cleanup()

    def test_triage_and_deterministic_lock_repair_solves_abba_with_zero_llm_calls(self):
        client = ConcirClient(self.binary, workdir=self.root / "triage-calls", timeout=30.0)
        buggy = json.loads(ABBA_BUGGY.read_text(encoding="utf-8"))
        cpath = self.root / "triage_contract.json"
        cpath.write_text(json.dumps(self.contract), encoding="utf-8")

        ver = verify_model_candidate(
            client=client,
            program_dict=buggy,
            program_path=ABBA_BUGGY,
            contract_path=cpath,
            attempt_dir=self.root / "triage-ver",
            engine="petri",
        )
        self.assertFalse(ver.accepted)
        triage = triage_verification_failure(ver)
        self.assertEqual(triage.triage_category, "lock_order_deadlock")
        self.assertTrue(triage.can_deterministic_repair)
        self.assertTrue(len(triage.causal_trace) > 0)

        rep_res, rep_ver = try_deterministic_lock_repair(
            client,
            ABBA_BUGGY,
            cpath,
            self.root / "triage-det",
            engine="petri",
        )
        self.assertEqual(rep_res.status, "repaired")
        self.assertIsNotNone(rep_ver)
        assert rep_ver is not None
        self.assertTrue(rep_ver.accepted)


if __name__ == "__main__":
    unittest.main()
