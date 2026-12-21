"""Integration tests against the real ``concir-backend`` binary."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from tests._helpers import (
    FIXTURES,
    broken_program,
    fixture_text,
    real_binary,
)


class ConcirIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concir-backend binary not found (set CONCIR_BACKEND)")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.work = Path(cls._tmp.name)

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "_tmp"):
            cls._tmp.cleanup()

    def client(self):
        return ConcirClient(self.binary, workdir=self.work / "calls", timeout=30.0)

    def test_check_valid_and_invalid(self):
        c = self.client()
        r = c.check(FIXTURES / "already_correct.json")
        self.assertEqual((r.kind, r.status), ("semantic", "valid"))
        broken = self.work / "broken.json"
        broken.write_text(json.dumps(broken_program()))
        r = c.check(broken)
        self.assertEqual((r.kind, r.status), ("semantic", "invalid"))
        self.assertTrue(r.payload.get("diagnostics"))

    def test_support_supported_and_unsupported(self):
        c = self.client()
        r = c.support(FIXTURES / "single_cycle.json")
        self.assertEqual((r.kind, r.status), ("semantic", "supported"))
        # RwLock is supported in v5; abstract_step exercises the unsupported path.
        r_rw = c.support(FIXTURES / "rwlock_unsupported.json")
        self.assertEqual((r_rw.kind, r_rw.status), ("semantic", "supported"))
        r_unsup = c.support(FIXTURES / "abstract_unsupported.json")
        self.assertEqual((r_unsup.kind, r_unsup.status), ("semantic", "unsupported"))

    def test_explore_all_outcomes(self):
        c = self.client()
        r = c.explore(FIXTURES / "single_cycle.json", FIXTURES / "single_cycle_contract.json")
        self.assertEqual((r.kind, r.status), ("semantic", "fail"))
        self.assertTrue(r.complete)
        r = c.explore(FIXTURES / "already_correct.json", FIXTURES / "already_correct_contract.json")
        self.assertEqual((r.kind, r.status), ("semantic", "pass"))
        r = c.explore(FIXTURES / "finite_call_loop.json", FIXTURES / "tiny_bounds_contract.json")
        self.assertEqual((r.kind, r.status), ("semantic", "unknown"))
        # RwLock deadlock fixture now verifies and detects the deadlock (fail); abstract_step returns unsupported.
        r_rw = c.explore(FIXTURES / "rwlock_unsupported.json", FIXTURES / "rwlock_unsupported_contract.json")
        self.assertEqual((r_rw.kind, r_rw.status), ("semantic", "fail"))
        r_unsup = c.explore(FIXTURES / "abstract_unsupported.json", FIXTURES / "rwlock_unsupported_contract.json")
        self.assertEqual((r_unsup.kind, r_unsup.status), ("semantic", "unsupported"))

    def test_repair_and_retired_replay_placeholder(self):
        c = self.client()
        r = c.repair(
            FIXTURES / "single_cycle.json",
            FIXTURES / "single_cycle_contract.json",
            strategy="c",
        )
        self.assertEqual((r.kind, r.status), ("semantic", "repaired"))
        self.assertIsNotNone(r.artifact_path)
        artifact = json.loads(Path(r.artifact_path).read_text(encoding="utf-8"))
        self.assertEqual(artifact.get("outcome"), "repaired")
        repaired_prog = artifact.get("accepted_program") or (r.payload or {}).get("accepted_program")
        self.assertIsInstance(repaired_prog, dict)
        re_exp = c.explore(repaired_prog, FIXTURES / "single_cycle_contract.json")
        self.assertEqual((re_exp.kind, re_exp.status), ("semantic", "pass"))

        # Legacy replay is retired in unified concverify and returns an explicit placeholder.
        rp = c.replay(r.artifact_path)
        self.assertEqual((rp.kind, rp.status), ("semantic", "unsupported"))
        self.assertTrue((rp.payload or {}).get("retired"))

    def test_retired_legacy_commands_return_explicit_placeholders(self):
        c = self.client()
        for res in (
            c.repair_context(FIXTURES / "single_cycle.json", FIXTURES / "single_cycle_contract.json"),
            c.evaluate_patch({}, {}),
            c.check_req({"schema": "concir-req-ir/1"}),
            c.verify_design({"schema": "concir-req-ir/1"}, FIXTURES / "single_cycle.json"),
            c.export_cvn(FIXTURES / "already_correct.json"),
        ):
            self.assertEqual((res.kind, res.status), ("semantic", "unsupported"))
            self.assertTrue((res.payload or {}).get("retired"))


if __name__ == "__main__":
    unittest.main()
