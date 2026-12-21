"""Offline integration with the installed release pair."""
import json
from pathlib import Path
import tempfile
import unittest

from concplan.core.concverify_client import ConcverifyClient
from concplan.core.toolchain import find_concverify, find_concverify_mir


@unittest.skipUnless(find_concverify() and find_concverify_mir(), "Build both ConcVerify binaries first")
class ConcverifyBackendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.client = ConcverifyClient()

    def analyze(self, source):
        crate = self.root / "crate with spaces"
        (crate / "src").mkdir(parents=True)
        (crate / "Cargo.toml").write_text(
            "[workspace]\n[package]\nname='fixture'\nversion='0.1.0'\nedition='2024'\n",
            encoding="utf-8",
        )
        (crate / "src/main.rs").write_text(source, encoding="utf-8")
        return self.client.analyze_crate(crate, self.root / "reports")

    def test_same_worker(self):
        report = self.analyze("""
use std::sync::{Arc, Mutex};
fn w1(m: Arc<Mutex<u64>>) { let _g = m.lock().unwrap(); }
fn main() {
    let a = Arc::new(Mutex::new(0));
    let b = a.clone();
    let h = std::thread::spawn(move || w1(a));
    let k = std::thread::spawn(move || w1(b));
    h.join().unwrap();
    k.join().unwrap();
}
""")
        self.assertEqual(report["verdict"], "PASS", report)
        self.assertTrue(report["complete"])

    def test_unsafe_unknown(self):
        report = self.analyze("fn main() { unsafe { std::hint::unreachable_unchecked() } }")
        self.assertEqual(report["verdict"], "UNKNOWN", report)
        self.assertFalse(report["facts"]["soundness_boundary"]["unsafe_free"])

    def test_domain(self):
        self.analyze("""
struct Pool { active: u64 }
fn take(m: &std::sync::Mutex<Pool>, cap: u64) {
    let mut guard = m.lock().unwrap();
    guard.active += 1;
}
fn main() {}
""")
        contract = self.root / "contract.json"
        contract.write_text(json.dumps({
            "name": "leases",
            "domain_invariants": [{"kind": "bounds", "id": "capacity",
                                   "expr": {"Var": "active"}, "min": {"Int": 0},
                                   "max": {"Var": "cap"}}],
        }), encoding="utf-8")
        report = self.client.verify_domain(
            self.root / "reports/concplan-out/concverify/sync_ir.json", contract, self.root
        )
        self.assertIn("domain", report, report)
        if any(row["reason"] == "solver_unavailable" for row in report["domain"]):
            self.assertEqual(report["verdict"], "UNKNOWN")
        else:
            self.assertEqual(report["verdict"], "FAIL", report)
            witness = next(row["model"] for row in report["domain"] if row["verdict"] == "FAIL")
            self.assertEqual(witness["active"], witness["cap"])

