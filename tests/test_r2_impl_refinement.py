"""Unified MIR refinement & aggregate_statuses tests against concverify + concverify-mir."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from concplan.code_verify.verifier import aggregate_statuses
from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_concverify, find_concverify_mir


def _extract_sync_ir(
    concverify_bin: Path,
    mir_bin: Path,
    work_dir: Path,
    rust_src: str,
) -> Path:
    crate_dir = work_dir / "crate"
    (crate_dir / "src").mkdir(parents=True, exist_ok=True)
    (crate_dir / "Cargo.toml").write_text(
        '[workspace]\n[package]\nname = "r2_real_crate"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (crate_dir / "src" / "main.rs").write_text(rust_src, encoding="utf-8")
    out_path = work_dir / "sync_ir.json"
    env = dict(os.environ)
    env["CONCVERIFY_MIR"] = str(mir_bin)
    env["CARGO_NET_OFFLINE"] = "true"
    proc = subprocess.run(
        [
            str(concverify_bin),
            "extract-mir",
            "--project-dir",
            str(crate_dir),
            "--out",
            str(out_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if not out_path.is_file():
        raise AssertionError(
            f"concverify extract-mir did not produce {out_path} (rc={proc.returncode}): "
            f"{proc.stdout}\n{proc.stderr}"
        )
    return out_path


class R2ImplRefinementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = find_concverify()
        if cls.binary is None:
            raise unittest.SkipTest("concverify binary required")
        cls.mir_bin = find_concverify_mir()

    def test_real_rust_mir_refinement_joint_vs_split_and_early_release(self) -> None:
        """End-to-end Rust -> concverify-mir -> concverify verify-refinement."""
        if self.mir_bin is None:
            self.skipTest("concverify-mir binary required")

        rust_joint = """
use std::sync::{Arc, Mutex};
struct Shared { a: Mutex<i64>, b: Mutex<i64> }
fn w1(s: Arc<Shared>) {
    let _ga = s.a.lock().unwrap();
    let _gb = s.b.lock().unwrap();
}
fn main() {
    let s = Arc::new(Shared { a: Mutex::new(0), b: Mutex::new(0) });
    let s1 = Arc::clone(&s);
    let h = std::thread::spawn(move || w1(s1));
    h.join().unwrap();
}
"""
        rust_split = """
use std::sync::{Arc, Mutex};
struct Shared { a: Mutex<i64>, b: Mutex<i64> }
fn w1(s: Arc<Shared>) {
    let _ga = s.a.lock().unwrap();
}
fn w2(s: Arc<Shared>) {
    let _gb = s.b.lock().unwrap();
}
fn main() {
    let s = Arc::new(Shared { a: Mutex::new(0), b: Mutex::new(0) });
    let s1 = Arc::clone(&s);
    let s2 = Arc::clone(&s);
    let h1 = std::thread::spawn(move || w1(s1));
    let h2 = std::thread::spawn(move || w2(s2));
    h1.join().unwrap();
    h2.join().unwrap();
}
"""
        rust_early = """
use std::sync::{Arc, Mutex};
struct Shared { a: Mutex<i64>, b: Mutex<i64> }
fn w1(s: Arc<Shared>) {
    { let _ga = s.a.lock().unwrap(); }
    { let _gb = s.b.lock().unwrap(); }
}
fn main() {
    let s = Arc::new(Shared { a: Mutex::new(0), b: Mutex::new(0) });
    let s1 = Arc::clone(&s);
    let h = std::thread::spawn(move || w1(s1));
    h.join().unwrap();
}
"""
        spec_base = {
            "program": "real_mir_locks",
            "version": "4.0.0",
            "entry": "main::main",
            "modules": [{
                "name": "main",
                "resources": [
                    {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                ],
                "functions": [
                    {
                        "name": "main",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"},
                            {"sid": "s2", "kind": "join", "handle": "h1"},
                            {"sid": "s3", "kind": "return"},
                        ],
                    },
                    {
                        "name": "w1",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                            {"sid": "s2", "kind": "mutex_lock", "resource": "b"},
                            {"sid": "s3", "kind": "mutex_unlock", "resource": "b"},
                            {"sid": "s4", "kind": "mutex_unlock", "resource": "a"},
                            {"sid": "s5", "kind": "return"},
                        ],
                    },
                ],
            }],
        }
        contract_holds = {
            "name": "real_holds_all",
            "properties": [{"id": "dl", "kind": "deadlock_free"}],
            "preserved": [{
                "kind": "reachable",
                "description": "w1 holds a and b simultaneously",
                "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::lock_a", "main::lock_b"]},
            }],
        }
        contract_never = {
            "name": "real_never_holds_all",
            "properties": [{"id": "dl", "kind": "deadlock_free"}],
            "preserved": [{
                "kind": "always",
                "description": "w1 never holds a and b simultaneously",
                "invariant": {"kind": "never_holds_all", "function": "main::w1", "resources": ["main::lock_a", "main::lock_b"]},
            }],
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cl = ConcirClient(self.binary, workdir=root / "calls")

            sp = root / "spec_joint.json"
            sp.write_text(json.dumps(spec_base), encoding="utf-8")
            ch = root / "ch.json"
            ch.write_text(json.dumps(contract_holds), encoding="utf-8")
            cn = root / "cn.json"
            cn.write_text(json.dumps(contract_never), encoding="utf-8")

            ir_joint = _extract_sync_ir(self.binary, self.mir_bin, root / "joint", rust_joint)
            r_jh = cl.verify_refinement(sp, ir_joint, contract_path=ch)
            self.assertEqual(r_jh.status, "pass", r_jh)
            self.assertEqual(cl.verify_refinement(sp, ir_joint, contract_path=cn).status, "fail")

            spec_split = copy.deepcopy(spec_base)
            spec_split["modules"][0]["functions"] = [
                {
                    "name": "main",
                    "kind": "normal",
                    "body": [
                        {"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"},
                        {"sid": "s2", "kind": "spawn", "func": "w2", "handle": "h2"},
                        {"sid": "s3", "kind": "join", "handle": "h1"},
                        {"sid": "s4", "kind": "join", "handle": "h2"},
                        {"sid": "s5", "kind": "return"},
                    ],
                },
                {
                    "name": "w1",
                    "kind": "normal",
                    "body": [
                        {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                        {"sid": "s2", "kind": "mutex_unlock", "resource": "a"},
                        {"sid": "s3", "kind": "return"},
                    ],
                },
                {
                    "name": "w2",
                    "kind": "normal",
                    "body": [
                        {"sid": "s1", "kind": "mutex_lock", "resource": "b"},
                        {"sid": "s2", "kind": "mutex_unlock", "resource": "b"},
                        {"sid": "s3", "kind": "return"},
                    ],
                },
            ]
            sp_split = root / "spec_split.json"
            sp_split.write_text(json.dumps(spec_split), encoding="utf-8")
            ir_split = _extract_sync_ir(self.binary, self.mir_bin, root / "split", rust_split)
            self.assertEqual(cl.verify_refinement(sp_split, ir_split, contract_path=ch).status, "fail")
            self.assertEqual(cl.verify_refinement(sp_split, ir_split, contract_path=cn).status, "pass")

            spec_early = copy.deepcopy(spec_base)
            spec_early["modules"][0]["functions"][1]["body"] = [
                {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                {"sid": "s2", "kind": "mutex_unlock", "resource": "a"},
                {"sid": "s3", "kind": "mutex_lock", "resource": "b"},
                {"sid": "s4", "kind": "mutex_unlock", "resource": "b"},
                {"sid": "s5", "kind": "return"},
            ]
            sp_early = root / "spec_early.json"
            sp_early.write_text(json.dumps(spec_early), encoding="utf-8")
            ir_early = _extract_sync_ir(self.binary, self.mir_bin, root / "early", rust_early)
            self.assertEqual(cl.verify_refinement(sp_early, ir_early, contract_path=ch).status, "fail")
            self.assertEqual(cl.verify_refinement(sp_early, ir_early, contract_path=cn).status, "pass")

    def test_aggregate_statuses_never_defaults_empty_or_unknown_enum_to_pass(self) -> None:
        self.assertNotEqual(aggregate_statuses([]), "pass")
        self.assertNotEqual(aggregate_statuses(["pass", "not_run"]), "pass")
        self.assertNotEqual(aggregate_statuses(["pass", "skipped"]), "pass")
        self.assertNotEqual(aggregate_statuses(["pass", "invalid"]), "pass")
        self.assertNotEqual(aggregate_statuses(["weird_unknown_status"]), "pass")
        self.assertEqual(aggregate_statuses(["pass", "pass"]), "pass")


if __name__ == "__main__":
    unittest.main()
