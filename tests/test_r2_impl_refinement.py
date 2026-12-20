"""R2 P0-2 regression tests: per-instance lock attribution, missing evidence, truncation & real SPN extraction."""

from __future__ import annotations

import copy
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from concplan.code_verify.verifier import StaticVerificationReport, aggregate_statuses
from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_concir_backend, find_spn
from tests._helpers import real_binary


def _split_lock_model_and_net() -> tuple[dict, dict]:
    spec = {
        "program": "demo_account_transfer",
        "version": "4.0.0",
        "entry": "main::main",
        "modules": [
            {
                "name": "main",
                "provides": {"resources": ["a", "b"], "functions": ["main", "w1", "w2"]},
                "requires": {"resources": [], "functions": []},
                "resources": [
                    {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                ],
                "protection": [],
                "functions": [
                    {
                        "name": "main",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "spawn", "handle": "h1", "func": "w1"},
                            {"sid": "s2", "kind": "spawn", "handle": "h2", "func": "w2"},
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
                ],
            }
        ],
    }
    net = {
        "schema": "concir-impl-net/1",
        "states": [
            {
                "id": i,
                "initial": i == 0,
                "terminal": i == 4,
                "held_locks": ["main::" + a for a in locks],
                "completed_functions": [] if i < 4 else ["main::w1", "main::w2"],
            }
            for i, locks in enumerate(["", "a", "ab", "a", ""])
        ],
        "transitions": [
            {
                "id": i,
                "name": str(i),
                "observable": True,
                "op": "mutex_" + ("lock" if i < 2 else "unlock"),
                "resource": "main::" + a,
                "fn_def_path": "main::w" + ("1" if a == "a" else "2"),
            }
            for i, a in enumerate("abba")
        ],
        "edges": [{"from": i, "to": i + 1, "transition": i} for i in range(4)],
    }
    return spec, net


def _export_real_spn_impl_net(spn_bin: Path, tmp_root: Path, main_rs: str) -> dict:
    crate = tmp_root / "rust_crate"
    (crate / "src").mkdir(parents=True, exist_ok=True)
    (crate / "Cargo.toml").write_text(
        '[package]\nname = "r2_real_crate"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (crate / "src" / "main.rs").write_text(main_rs, encoding="utf-8")
    impl_out = tmp_root / "impl_net.json"

    import os
    env = dict(os.environ)
    env["RUSTC_WRAPPER"] = str(spn_bin)
    env["SPN_FLAGS"] = f"--export-concir-net {impl_out.as_posix()}"
    env["CARGO_TARGET_DIR"] = str(tmp_root / "target-spn")
    env["CARGO_NET_OFFLINE"] = "true"
    env["RUSTUP_TOOLCHAIN"] = "nightly-2026-11-25"
    tc_root = Path(env.get("RUSTUP_HOME") or (Path.home() / ".rustup")) / "toolchains"
    for d in sorted(tc_root.iterdir()) if tc_root.is_dir() else []:
        if d.is_dir() and d.name.startswith("nightly-2026-11-25"):
            env["PATH"] = f"{d / 'bin'}{os.pathsep}{env.get('PATH', '')}"
            break

    proc = subprocess.run(
        ["cargo", "check", "--offline", "--no-default-features"],
        cwd=str(crate),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0 or not impl_out.is_file():
        raise AssertionError(f"spn export failed (rc={proc.returncode}): {proc.stderr}")
    return json.loads(impl_out.read_text(encoding="utf-8"))


class R2ImplRefinementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concir-backend binary required")
        cls.spn_bin = find_spn()

    def test_constructed_graphs_per_instance_attribution_truncation_missing_fields_and_initial_states(self) -> None:
        """[PROVENANCE: constructed_graph] Reproduces and guards all 7 P0-2 impl_net probes."""
        spec, base_net = _split_lock_model_and_net()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cl = ConcirClient(self.binary, workdir=root / "work")
            spec_path = root / "spec.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")

            def _run(tag: str, net_obj: dict, contract_obj: dict):
                cp = root / f"{tag}_c.json"
                ip = root / f"{tag}_n.json"
                cp.write_text(json.dumps(contract_obj), encoding="utf-8")
                ip.write_text(json.dumps(net_obj), encoding="utf-8")
                return cl.explore(spec_path, cp), cl.verify_refinement(spec_path, ip, contract_path=cp)

            # 1. Split locks (w1 locks a, w2 locks b): `holds_all(w1, [a, b])` MUST fail just like model.
            c_holds = {
                "name": "split_holds",
                "properties": [{"id": "dl", "kind": "deadlock_free"}],
                "preserved": [{
                    "kind": "reachable",
                    "description": "w1 holds both a and b",
                    "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                }],
            }
            ex_h, ref_h = _run("holds_all", base_net, c_holds)
            self.assertEqual(ex_h.status, "fail", ex_h)
            self.assertEqual(ref_h.status, "fail", ref_h)
            self.assertEqual(ref_h.payload["check_statuses"]["preserved_goals"], "fail")

            # 2. Split locks: `always never_holds_all(w1, [a, b])` MUST pass just like model.
            c_never = {
                "name": "split_never",
                "properties": [{"id": "dl", "kind": "deadlock_free"}],
                "preserved": [{
                    "kind": "always",
                    "description": "w1 never holds both",
                    "invariant": {"kind": "never_holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                }],
            }
            ex_n, ref_n = _run("never_holds_all", base_net, c_never)
            self.assertEqual(ex_n.status, "pass", ex_n)
            self.assertEqual(ref_n.status, "pass", ref_n)
            self.assertEqual(ref_n.payload["check_statuses"]["preserved_goals"], "pass")

            # 3. Same worker w1 genuinely holding BOTH a and b in one state -> holds_all PASS, never_holds_all FAIL.
            joint_net = copy.deepcopy(base_net)
            for tr in joint_net["transitions"]:
                tr["fn_def_path"] = "main::w1"
            joint_net["states"][2]["lock_holders"] = [
                {"instance_id": "t_w1", "function": "main::w1", "held_locks": ["main::a", "main::b"]}
            ]
            joint_spec = copy.deepcopy(spec)
            joint_spec["modules"][0]["functions"][1]["body"] = [
                {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                {"sid": "s2", "kind": "mutex_lock", "resource": "b"},
                {"sid": "s3", "kind": "mutex_unlock", "resource": "b"},
                {"sid": "s4", "kind": "mutex_unlock", "resource": "a"},
                {"sid": "s5", "kind": "return"},
            ]
            joint_spec["modules"][0]["functions"][2]["body"] = [{"sid": "s1", "kind": "return"}]
            js_path = root / "joint_spec.json"
            js_path.write_text(json.dumps(joint_spec), encoding="utf-8")
            cp_jh = root / "jh_c.json"
            cp_jh.write_text(json.dumps(c_holds), encoding="utf-8")
            ip_j = root / "j_n.json"
            ip_j.write_text(json.dumps(joint_net), encoding="utf-8")
            self.assertEqual(cl.verify_refinement(js_path, ip_j, contract_path=cp_jh).status, "pass")
            cp_jn = root / "jn_c.json"
            cp_jn.write_text(json.dumps(c_never), encoding="utf-8")
            self.assertEqual(cl.verify_refinement(js_path, ip_j, contract_path=cp_jn).status, "fail")

            # 4. Same function, two distinct instances (`t1` holds `a`, `t2` holds `b`):
            #    must NOT satisfy single-instance holds_all(main::w1, [a, b]).
            two_inst_net = copy.deepcopy(joint_net)
            two_inst_net["states"][2]["lock_holders"] = [
                {"instance_id": "inst_1", "function": "main::w1", "held_locks": ["main::a"]},
                {"instance_id": "inst_2", "function": "main::w1", "held_locks": ["main::b"]},
            ]
            ip_2i = root / "2i_n.json"
            ip_2i.write_text(json.dumps(two_inst_net), encoding="utf-8")
            self.assertEqual(cl.verify_refinement(js_path, ip_2i, contract_path=cp_jh).status, "fail")
            self.assertEqual(cl.verify_refinement(js_path, ip_2i, contract_path=cp_jn).status, "pass")

            # 5. Truncated BEFORE w1 completes -> MUST return `unknown` with NO `missing_preserved_goal`.
            trunc_net = copy.deepcopy(base_net)
            trunc_net["truncated"] = True
            trunc_net["states"] = trunc_net["states"][:3]
            trunc_net["edges"] = trunc_net["edges"][:2]
            c_w1 = {
                "name": "trunc_w1",
                "properties": [{"id": "dl", "kind": "deadlock_free"}],
                "preserved": [{
                    "kind": "reachable",
                    "description": "w1 finish",
                    "goal": {"kind": "function_completed", "function": "main::w1"},
                }],
            }
            _, ref_trunc = _run("trunc", trunc_net, c_w1)
            self.assertEqual(ref_trunc.status, "unknown", ref_trunc)
            self.assertEqual(ref_trunc.payload["check_statuses"]["preserved_goals"], "unknown")
            self.assertFalse(any(v["kind"] == "missing_preserved_goal" for v in ref_trunc.payload.get("violations", [])))

            # 6. Missing `held_locks` field (`no_evidence`) on `always mutex_free(a)` -> UNKNOWN (never pass).
            no_ev_net = copy.deepcopy(base_net)
            for st in no_ev_net["states"]:
                st.pop("held_locks", None)
            c_free = {
                "name": "free_a",
                "properties": [{"id": "dl", "kind": "deadlock_free"}],
                "preserved": [{
                    "kind": "always",
                    "description": "always free",
                    "invariant": {"kind": "mutex_free", "resource": "main::a"},
                }],
            }
            _, ref_no_ev = _run("no_ev", no_ev_net, c_free)
            self.assertEqual(ref_no_ev.status, "unknown", ref_no_ev)
            self.assertEqual(ref_no_ev.payload["check_statuses"]["preserved_goals"], "unknown")

            # 7. Legacy graph with ONLY global `held_locks` & unattributed transitions -> holds_all MUST be UNKNOWN.
            unattr_net = copy.deepcopy(base_net)
            for tr in unattr_net["transitions"]:
                tr.pop("fn_def_path", None)
            _, ref_unattr = _run("unattr", unattr_net, c_holds)
            self.assertEqual(ref_unattr.status, "unknown", ref_unattr)
            self.assertEqual(ref_unattr.payload["check_statuses"]["preserved_goals"], "unknown")

            # 8. Missing initial state and double initial state -> invalid (never pass/ordinary fail).
            miss_init = copy.deepcopy(base_net)
            miss_init["states"][0]["initial"] = False
            _, ref_mi = _run("miss_init", miss_init, {"name": "c", "properties": []})
            self.assertEqual(ref_mi.status, "invalid", ref_mi)
            self.assertFalse(ref_mi.payload.get("impl_net_valid", True))

            dbl_init = copy.deepcopy(base_net)
            dbl_init["states"][1]["initial"] = True
            _, ref_di = _run("dbl_init", dbl_init, {"name": "c", "properties": []})
            self.assertEqual(ref_di.status, "invalid", ref_di)
            self.assertFalse(ref_di.payload.get("impl_net_valid", True))

            # 9. Complete net missing w2 completion -> FAIL with missing_preserved_goal.
            neg_net = copy.deepcopy(base_net)
            neg_net["states"][4]["completed_functions"] = ["main::w1"]
            c_w2 = {
                "name": "neg_w2",
                "properties": [{"id": "dl", "kind": "deadlock_free"}],
                "preserved": [{
                    "kind": "reachable",
                    "description": "w2 finish",
                    "goal": {"kind": "function_completed", "function": "main::w2"},
                }],
            }
            _, ref_neg = _run("neg", neg_net, c_w2)
            self.assertEqual(ref_neg.status, "fail", ref_neg)
            self.assertEqual(ref_neg.payload["check_statuses"]["preserved_goals"], "fail")

    def test_real_rust_spn_to_mir_refinement_joint_vs_split_and_early_release(self) -> None:
        """[PROVENANCE: real_extraction] End-to-end Rust -> SPN -> ConcIR verify-refinement."""
        if self.spn_bin is None:
            self.skipTest("spn binary required")

        # Real Rust positive: `w1` holds BOTH `a` and `b` at once.
        rust_joint = """
use std::sync::{Arc, Mutex};
struct Shared { a: Mutex<()>, b: Mutex<()> }
fn w1(s: Arc<Shared>) {
    let _ga = s.a.lock().unwrap();
    let _gb = s.b.lock().unwrap();
}
fn main() {
    let s = Arc::new(Shared { a: Mutex::new(()), b: Mutex::new(()) });
    let s1 = Arc::clone(&s);
    let h = std::thread::spawn(move || w1(s1));
    h.join().unwrap();
}
"""
        # Real Rust negative 1: split locks across w1 and w2 (`w1` only locks `a`, `w2` only locks `b`).
        rust_split = """
use std::sync::{Arc, Mutex};
struct Shared { a: Mutex<()>, b: Mutex<()> }
fn w1(s: Arc<Shared>) {
    let _ga = s.a.lock().unwrap();
}
fn w2(s: Arc<Shared>) {
    let _gb = s.b.lock().unwrap();
}
fn main() {
    let s = Arc::new(Shared { a: Mutex::new(()), b: Mutex::new(()) });
    let s1 = Arc::clone(&s);
    let s2 = Arc::clone(&s);
    let h1 = std::thread::spawn(move || w1(s1));
    let h2 = std::thread::spawn(move || w2(s2));
    h1.join().unwrap();
    h2.join().unwrap();
}
"""
        # Real Rust negative 2: `w1` releases `a` early before locking `b`.
        rust_early = """
use std::sync::{Arc, Mutex};
struct Shared { a: Mutex<()>, b: Mutex<()> }
fn w1(s: Arc<Shared>) {
    { let _ga = s.a.lock().unwrap(); }
    { let _gb = s.b.lock().unwrap(); }
}
fn main() {
    let s = Arc::new(Shared { a: Mutex::new(()), b: Mutex::new(()) });
    let s1 = Arc::clone(&s);
    let h = std::thread::spawn(move || w1(s1));
    h.join().unwrap();
}
"""
        spec_base = {
            "program": "real_spn_locks",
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
                "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
            }],
        }
        contract_never = {
            "name": "real_never_holds_all",
            "properties": [{"id": "dl", "kind": "deadlock_free"}],
            "preserved": [{
                "kind": "always",
                "description": "w1 never holds a and b simultaneously",
                "invariant": {"kind": "never_holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
            }],
        }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cl = ConcirClient(self.binary, workdir=root / "calls")

            # Test real joint Rust.
            net_joint = _export_real_spn_impl_net(self.spn_bin, root / "joint", rust_joint)
            self.assertTrue(any("lock_holders" in st for st in net_joint.get("states", [])), net_joint)
            sp = root / "spec_joint.json"
            sp.write_text(json.dumps(spec_base), encoding="utf-8")
            ij = root / "net_joint.json"
            ij.write_text(json.dumps(net_joint), encoding="utf-8")
            ch = root / "ch.json"
            ch.write_text(json.dumps(contract_holds), encoding="utf-8")
            cn = root / "cn.json"
            cn.write_text(json.dumps(contract_never), encoding="utf-8")
            r_jh = cl.verify_refinement(sp, ij, contract_path=ch)
            self.assertEqual(r_jh.status, "pass", r_jh)
            self.assertEqual(cl.verify_refinement(sp, ij, contract_path=cn).status, "fail")

            # Test real split Rust (w1->a, w2->b): holds_all(w1,[a,b]) MUST FAIL, never_holds_all MUST PASS.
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
            net_split = _export_real_spn_impl_net(self.spn_bin, root / "split", rust_split)
            isplit = root / "net_split.json"
            isplit.write_text(json.dumps(net_split), encoding="utf-8")
            self.assertEqual(cl.verify_refinement(sp_split, isplit, contract_path=ch).status, "fail")
            self.assertEqual(cl.verify_refinement(sp_split, isplit, contract_path=cn).status, "pass")

            # Test real early-release Rust: w1 drops a before locking b -> holds_all MUST FAIL.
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
            net_early = _export_real_spn_impl_net(self.spn_bin, root / "early", rust_early)
            iearly = root / "net_early.json"
            iearly.write_text(json.dumps(net_early), encoding="utf-8")
            self.assertEqual(cl.verify_refinement(sp_early, iearly, contract_path=ch).status, "fail")
            self.assertEqual(cl.verify_refinement(sp_early, iearly, contract_path=cn).status, "pass")

    def test_aggregate_statuses_never_defaults_empty_or_unknown_enum_to_pass(self) -> None:
        self.assertNotEqual(aggregate_statuses([]), "pass")
        self.assertNotEqual(aggregate_statuses(["pass", "not_run"]), "pass")
        self.assertNotEqual(aggregate_statuses(["pass", "skipped"]), "pass")
        self.assertNotEqual(aggregate_statuses(["pass", "invalid"]), "pass")
        self.assertNotEqual(aggregate_statuses(["weird_unknown_status"]), "pass")
        self.assertEqual(aggregate_statuses(["pass", "pass"]), "pass")


if __name__ == "__main__":
    unittest.main()
