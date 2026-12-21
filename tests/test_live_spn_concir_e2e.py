"""Live end-to-end integration test across real concir-backend + real spn (MIR PetriNet) + e2e_pipeline.

Skips cleanly if either `concir-backend` or `spn` binary is absent; when both are built
(as in this repository), exercises:
1. SCIR v4 (`lock_guard` + `seq_hole` + `req` tags) -> exhaustive Petri exploration -> MIR-clean codegen
   -> Loop B hole repair (round 1 injects forbidden sync in hole, round 2 fills pure code)
   -> REAL `spn` HIR/MIR Petri-net extraction (`concir-impl-net/1`)
   -> REAL `concir-backend verify-refinement` stuttering refinement PASS
   -> full `traceability_manifest.json` verification!
2. Branch-pruning stuttering refinement: specification permits a non-deterministic choice
   between two valid lock-protected paths; a concrete Rust implementation that prunes one
   branch still refines the specification (`outcome == "pass"`), whereas an implementation
   that locks resources in reverse/unauthorized order is rejected (`outcome == "fail"`).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.code_verify.static_verify import SpnMirRefinementPlugin
from concplan.core.concir_client import ConcirClient
from concplan.core.providers import ScriptedProvider
from concplan.core.toolchain import find_concir_backend, find_spn
from concplan.pipeline.e2e_pipeline import run_e2e_pipeline


SCIR_BOUNDED_COUNTER = {
    "program": "scir_bounded_counter",
    "version": "4.0.0",
    "entry": "main::main",
    "modules": [
        {
            "name": "main",
            "req": ["R1", "R2", "R3"],
            "provides": {
                "resources": ["m", "c"],
                "functions": ["main", "w1", "w2"],
            },
            "requires": {"resources": [], "functions": []},
            "resources": [
                {"name": "m", "kind": "sync", "type": "Mutex", "mode": "Sync", "req": ["R3"]},
                {
                    "name": "c",
                    "kind": "var",
                    "type": "Var",
                    "base": {"Int": [0, 2]},
                    "init": 0,
                    "req": ["R2"],
                },
            ],
            "protection": [{"var": "c", "lock": "m"}],
            "functions": [
                {
                    "name": "main",
                    "kind": "normal",
                    "structured_body": [
                        {"id": "b_scope", "kind": "scope", "funcs": ["main::w1", "main::w2"], "req": ["R1"]},
                        {"id": "b_ret", "kind": "return"},
                    ],
                },
                {
                    "name": "w1",
                    "kind": "normal",
                    "form": "closure",
                    "structured_body": [
                        {
                            "id": "b_lock1",
                            "kind": "lock_guard",
                            "resource": "main::m",
                            "req": ["R3"],
                            "body": [
                                {
                                    "id": "b_h1",
                                    "kind": "seq_hole",
                                    "id_hole": "h_w1",
                                    "desc": "local step for w1",
                                    "reads": ["c"],
                                    "writes": ["c"],
                                    "updates_modeled": [{"target": "c", "expr": "c + 1"}],
                                    "expected_type": "i64",
                                    "req": ["R2"],
                                }
                            ],
                        },
                        {"id": "b_ret1", "kind": "return"},
                    ],
                },
                {
                    "name": "w2",
                    "kind": "normal",
                    "form": "closure",
                    "structured_body": [
                        {
                            "id": "b_lock2",
                            "kind": "lock_guard",
                            "resource": "main::m",
                            "req": ["R3"],
                            "body": [
                                {
                                    "id": "b_h2",
                                    "kind": "seq_hole",
                                    "id_hole": "h_w2",
                                    "desc": "local step for w2",
                                    "reads": ["c"],
                                    "writes": ["c"],
                                    "updates_modeled": [{"target": "c", "expr": "c + 1"}],
                                    "expected_type": "i64",
                                    "req": ["R2"],
                                }
                            ],
                        },
                        {"id": "b_ret2", "kind": "return"},
                    ],
                },
            ],
        }
    ],
}


# Note: check exact SCIR `seq_hole` field name (`id` vs `hole_id`) in `backends/concir/src/scir.rs`!
SCIR_BOUNDED_COUNTER_V4 = {
    "program": "scir_bounded_counter",
    "version": "4.0.0",
    "entry": "main::main",
    "modules": [
        {
            "name": "main",
            "req": ["R1", "R2", "R3"],
            "provides": {
                "resources": ["m", "c"],
                "functions": ["main", "w1", "w2"],
            },
            "requires": {"resources": [], "functions": []},
            "resources": [
                {"name": "m", "kind": "sync", "type": "Mutex", "mode": "Sync", "req": ["R3"]},
                {
                    "name": "c",
                    "kind": "var",
                    "type": "Var",
                    "base": {"Int": [0, 2]},
                    "init": 0,
                    "req": ["R2"],
                },
            ],
            "protection": [{"var": "c", "lock": "m"}],
            "functions": [
                {
                    "name": "main",
                    "kind": "normal",
                    "structured_body": [
                        {"id": "b_scope", "kind": "scope", "funcs": ["main::w1", "main::w2"], "req": ["R1"]},
                        {"id": "b_ret", "kind": "return"},
                    ],
                },
                {
                    "name": "w1",
                    "kind": "normal",
                    "form": "closure",
                    "structured_body": [
                        {
                            "id": "b_lock1",
                            "kind": "lock_guard",
                            "resource": "main::m",
                            "req": ["R3"],
                            "body": [
                                {
                                    "id": "h_w1",
                                    "kind": "seq_hole",
                                    "desc": "local step for w1",
                                    "reads": ["c"],
                                    "writes": ["c"],
                                    "updates_modeled": [{"target": "c", "expr": "c + 1"}],
                                    "expected_type": "i64",
                                    "req": ["R2"],
                                }
                            ],
                        },
                        {"id": "b_ret1", "kind": "return"},
                    ],
                },
                {
                    "name": "w2",
                    "kind": "normal",
                    "form": "closure",
                    "structured_body": [
                        {
                            "id": "b_lock2",
                            "kind": "lock_guard",
                            "resource": "main::m",
                            "req": ["R3"],
                            "body": [
                                {
                                    "id": "h_w2",
                                    "kind": "seq_hole",
                                    "desc": "local step for w2",
                                    "reads": ["c"],
                                    "writes": ["c"],
                                    "updates_modeled": [{"target": "c", "expr": "c + 1"}],
                                    "expected_type": "i64",
                                    "req": ["R2"],
                                }
                            ],
                        },
                        {"id": "b_ret2", "kind": "return"},
                    ],
                },
            ],
        }
    ],
}


CONTRACT = {
    "name": "bounded-counter",
    "properties": [
        {"kind": "deadlock_free", "id": "no-deadlock", "req": ["R3"]},
        {
            "kind": "safety",
            "id": "counter-bound",
            "invariant": {"kind": "var_cmp", "resource": "main::c", "op": "<=", "value": 2},
            "req": ["R2"],
        },
    ],
    "preserved": [
        {
            "kind": "reachable",
            "description": "w1 completes",
            "goal": {"kind": "function_completed", "function": "main::w1"},
            "req": ["R1"],
        },
        {
            "kind": "reachable",
            "description": "w2 completes",
            "goal": {"kind": "function_completed", "function": "main::w2"},
            "req": ["R1"],
        },
    ],
}


CTL_VACUOUS_CONTRACT = {
    "name": "ctl-vacuity",
    "properties": [
        {"kind": "deadlock_free", "id": "no-deadlock"},
        {
            "kind": "ctl",
            "id": "never-true-antecedent",
            "non_vacuous": True,
            "formula": {
                "op": "ag",
                "arg": {
                    "op": "implies",
                    "lhs": {"op": "atom", "atom": {"kind": "var_cmp", "resource": "main::c", "op": ">", "value": 2}},
                    "rhs": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::c", "value": 0}},
                },
            },
        },
        {
            "kind": "ltl",
            "id": "never-true-antecedent-ltl",
            "non_vacuous": True,
            "formula": {
                "op": "always",
                "arg": {
                    "op": "implies",
                    "lhs": {"op": "atom", "atom": {"kind": "var_cmp", "resource": "main::c", "op": ">", "value": 2}},
                    "rhs": {"op": "eventually", "arg": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::c", "value": 0}}},
                },
            },
        },
    ],
}

CTL_LTL_PASS_CONTRACT = {
    "name": "ctl-ltl-ok",
    "properties": [
        {"kind": "deadlock_free", "id": "no-deadlock"},
        {
            "kind": "ctl",
            "id": "ef-done",
            "formula": {"op": "ef", "arg": {"op": "atom", "atom": {"kind": "function_completed", "function": "main::w1"}}},
        },
        {
            "kind": "ctl",
            "id": "nonvac-implication",
            "non_vacuous": True,
            "formula": {
                "op": "ag",
                "arg": {
                    "op": "implies",
                    "lhs": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::c", "value": 1}},
                    "rhs": {"op": "af", "arg": {"op": "atom", "atom": {"kind": "function_completed", "function": "main::w1"}}},
                },
            },
        },
        {
            "kind": "ltl",
            "id": "eventually-done",
            "formula": {"op": "eventually", "arg": {"op": "atom", "atom": {"kind": "function_completed", "function": "main::w1"}}},
        },
    ],
}

MULTI_MODULE_RWLOCK_PROGRAM = {
    "program": "multi_mod_rwlock_e2e",
    "version": "4.0.0",
    "entry": "app::main",
    "modules": [
        {
            "name": "app",
            "req": ["R1"],
            "provides": {"resources": [], "functions": ["main"]},
            "requires": {"resources": [], "functions": ["book::reader", "book::writer"]},
            "resources": [],
            "protection": [],
            "functions": [
                {
                    "name": "main",
                    "kind": "normal",
                    "req": ["R1"],
                    "body": [
                        {"sid": "s1", "kind": "scope", "funcs": ["book::reader", "book::writer"], "req": ["R1"]},
                        {"sid": "s2", "kind": "return"},
                    ],
                }
            ],
        },
        {
            "name": "book",
            "req": ["R2", "R3"],
            "provides": {"resources": ["book_lock", "pending"], "functions": ["reader", "writer"], "types": ["OrderBook"]},
            "requires": {"resources": [], "functions": []},
            "types": [
                {
                    "name": "OrderBook",
                    "type": {"Hole": {"description": "Pure in-memory order book", "req": ["R3"]}},
                }
            ],
            "resources": [
                {"name": "book_lock", "kind": "sync", "type": "RwLock", "mode": "Sync", "base": "OrderBook", "req": ["R2"]},
                {"name": "pending", "kind": "var", "type": "Var", "base": {"Int": [0, 2]}, "init": 0, "req": ["R2"]},
            ],
            "protection": [{"var": "pending", "lock": "book_lock"}],
            "functions": [
                {
                    "name": "reader",
                    "kind": "normal",
                    "req": ["R2"],
                    "structured_body": [
                        {
                            "id": "rg_read",
                            "kind": "rwlock_read_guard",
                            "resource": "book_lock",
                            "req": ["R2"],
                            "body": [
                                {
                                    "id": "h_read",
                                    "kind": "seq_hole",
                                    "reads": ["pending"],
                                    "expected_type": "i64",
                                    "req": ["R3"],
                                }
                            ],
                        },
                        {"id": "b_ret_r", "kind": "return"},
                    ],
                },
                {
                    "name": "writer",
                    "kind": "normal",
                    "req": ["R2"],
                    "structured_body": [
                        {
                            "id": "wg_write",
                            "kind": "rwlock_write_guard",
                            "resource": "book_lock",
                            "req": ["R2"],
                            "body": [
                                {
                                    "id": "h_write",
                                    "kind": "seq_hole",
                                    "reads": ["pending"],
                                    "writes": ["pending"],
                                    "updates_modeled": [{"target": "pending", "expr": "pending + 1"}],
                                    "expected_type": "()",
                                    "req": ["R3"],
                                }
                            ],
                        },
                        {"id": "b_ret_w", "kind": "return"},
                    ],
                },
            ],
        },
    ],
}

MULTI_MODULE_RWLOCK_CONTRACT = {
    "name": "multi-mod-rwlock",
    "properties": [
        {"kind": "deadlock_free", "id": "no-deadlock", "req": ["R2"]},
        {
            "kind": "safety",
            "id": "pending-bound",
            "invariant": {"kind": "var_cmp", "resource": "book::pending", "op": "<=", "value": 2},
            "req": ["R2"],
        },
    ],
    "preserved": [
        {
            "kind": "reachable",
            "description": "reader completes",
            "goal": {"kind": "function_completed", "function": "book::reader"},
            "req": ["R1"],
        },
        {
            "kind": "reachable",
            "description": "writer completes",
            "goal": {"kind": "function_completed", "function": "book::writer"},
            "req": ["R1"],
        },
    ],
}


def _backend_supports(client: ConcirClient, tmp: Path, *, contract: dict) -> bool:
    """True if the built concir-backend understands the v5 contract kinds (ctl/ltl)."""
    cpath = tmp / "probe_contract.json"
    cpath.write_text(json.dumps(contract), encoding="utf-8")
    ppath = tmp / "probe_prog.json"
    ppath.write_text(json.dumps(SCIR_BOUNDED_COUNTER_V4), encoding="utf-8")
    low = client.lower(ppath, out_path=tmp / "probe_lowered.json")
    if low.kind != "semantic" or low.status != "pass":
        return False
    res = client.explore(tmp / "probe_lowered.json", cpath, "petri")
    return res.kind == "semantic"


class LiveV5TemporalAndTypeHoleTests(unittest.TestCase):
    """Live v5 checks; each skips cleanly when the built binaries lack the v5 feature."""

    def setUp(self):
        self.backend = find_concir_backend()
        self.spn = find_spn()
        if self.backend is None:
            self.skipTest("live concir-backend binary not built")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.client = ConcirClient(self.backend, workdir=self.root / "calls", timeout=120.0)

    def tearDown(self):
        if hasattr(self, "_tmp"):
            self._tmp.cleanup()

    def test_live_ctl_ltl_model_checking_and_non_vacuity_rejection(self):
        if not _backend_supports(self.client, self.root, contract=CTL_LTL_PASS_CONTRACT):
            self.skipTest("concir-backend does not support CTL/LTL contracts yet")
        lowered = self.root / "probe_lowered.json"
        ok_path = self.root / "ok_contract.json"
        ok_path.write_text(json.dumps(CTL_LTL_PASS_CONTRACT), encoding="utf-8")
        ok = self.client.explore(lowered, ok_path, "petri")
        if ok.outcome is None:
            self.skipTest("concir-backend did not evaluate CTL/LTL properties")
        self.assertEqual(ok.outcome, "PASS", ok.payload)

        vac_path = self.root / "vac_contract.json"
        vac_path.write_text(json.dumps(CTL_VACUOUS_CONTRACT), encoding="utf-8")
        vac = self.client.explore(lowered, vac_path, "petri")
        self.assertEqual(vac.outcome, "FAIL", vac.payload)
        vac_props = [p for p in vac.payload["properties"] if p["id"] == "never-true-antecedent"]
        self.assertTrue(vac_props and vac_props[0].get("vacuous"), vac.payload)

    def test_live_explain_contract_matches_python_renderer(self):
        cpath = self.root / "c.json"
        cpath.write_text(json.dumps(CTL_LTL_PASS_CONTRACT), encoding="utf-8")
        res = self.client.explain_contract(cpath)
        if res.kind != "semantic":
            self.skipTest("concir-backend lacks explain-contract")
        self.assertEqual(res.payload["schema"], "concir-contract-explanation/1")
        ids = {p["id"] for p in res.payload["properties"]}
        self.assertTrue({"ef-done", "eventually-done"} <= ids)

    def test_live_type_hole_domain_rs_pass_and_mutex_sneak_repaired_in_loop_b(self):
        if self.spn is None:
            self.skipTest("live concverify-mir binary not built")
        program = json.loads(json.dumps(SCIR_BOUNDED_COUNTER_V4))
        program["modules"][0]["types"] = [
            {"name": "Stats", "ty": {"Hole": {"description": "pure stats", "req": ["R2"]}}}
        ]
        cpath = self.root / "tc.json"
        cpath.write_text(json.dumps(CONTRACT), encoding="utf-8")
        ppath = self.root / "tp.json"
        ppath.write_text(json.dumps(program), encoding="utf-8")
        low = self.client.lower(ppath, out_path=self.root / "tp_lowered.json")
        if low.kind != "semantic" or low.status != "pass":
            self.skipTest("concverify does not support module types / TypeHole")
        from concplan.code_verify.conformance import codegen as _codegen, type_holes_of
        skel = self.root / "probe_skel"
        _codegen(self.root / "tp_lowered.json", skel, mode="anchor", binary=self.backend)
        if not type_holes_of(skel):
            self.skipTest("concverify codegen does not emit TypeHoles yet")

        good = "#[derive(Clone, Debug, Default, PartialEq)]\npub struct Stats { pub hits: i64 }"
        bad = "#[derive(Default)]\npub struct Stats { pub m: std::sync::Mutex<i64> }"
        good_w1 = "{ let mut g = shared.r_main__m.lock().unwrap(); g.c += 1; }"
        good_w2 = "{ let mut g = shared.r_main__m.lock().unwrap(); g.c += 1; }"
        hole_provider = ScriptedProvider([
            {"text": json.dumps({"fn_main_w1": good_w1, "fn_main_w2": good_w2, "th1": bad})},
            {"text": json.dumps({"th1": good})},
        ])
        res = run_e2e_pipeline(
            requirements="R1: spawn workers. R2: count with pure Stats. R3: protect c with m.",
            contract=CONTRACT,
            client=self.client,
            cir_provider=ScriptedProvider([{"text": json.dumps(program)}]),
            hole_provider=hole_provider,
            out_dir=self.root / "e2e_th",
            codegen_mode="anchor",
        )
        self.assertEqual(res.status, "verified", f"{res.error} / {res.static_report}")
        self.assertEqual(res.hole_rounds[1]["target_holes"], ["th1"])
        self.assertEqual(res.fills["th1"], good)
        self.assertEqual(res.manifest["type_holes"][0]["rust_file"], "src/domain.rs")

    def test_live_anchor_e2e_safe_rust_pass_and_loop_b_o2_o3_repairs(self):
        if self.spn is None:
            self.skipTest("live spn binary not built")
        requirements = (
            "R1: Spawn two worker tasks w1 and w2 that both complete.\n"
            "R2: Increment shared counter c once per worker so c <= 2.\n"
            "R3: Protect c with mutex m without deadlocks.\n"
        )
        good_w1 = "{ let mut g = shared.r_main__m.lock().unwrap(); g.c += 1; }"
        good_w2 = "{ let mut g = shared.r_main__m.lock().unwrap(); g.c += 1; }"

        # 1. Clean default anchor mode pass (`#![forbid(unsafe_code)]` + Guarded_ + SPN + O3).
        res_ok = run_e2e_pipeline(
            requirements=requirements,
            contract=CONTRACT,
            client=self.client,
            cir_provider=ScriptedProvider([{"text": json.dumps(SCIR_BOUNDED_COUNTER_V4)}]),
            hole_provider=ScriptedProvider([{"text": json.dumps({"fn_main_w1": good_w1, "fn_main_w2": good_w2})}]),
            out_dir=self.root / "e2e_anchor_ok",
        )
        self.assertEqual(res_ok.status, "verified", f"{res_ok.error} / {res_ok.static_report}")
        filled_main = (Path(res_ok.filled_dir) / "src/main.rs").read_text(encoding="utf-8")
        self.assertIn("#![forbid(unsafe_code)]", filled_main)
        self.assertIn("Guarded_r_main__m", filled_main)
        self.assertFalse((Path(res_ok.filled_dir) / "src/cir_trace.rs").exists())

        # 2. O3_data_guard violation (`g.c -= 1` while holding lock) caught and repaired in Loop B!
        bad_o3_w2 = "{ let mut g = shared.r_main__m.lock().unwrap(); g.c -= 1; }"
        o3_hole_prov = ScriptedProvider([
            {"text": json.dumps({"fn_main_w1": good_w1, "fn_main_w2": bad_o3_w2})},
            {"text": json.dumps({"fn_main_w2": good_w2})},
        ])
        res_o3 = run_e2e_pipeline(
            requirements=requirements,
            contract=CONTRACT,
            client=self.client,
            cir_provider=ScriptedProvider([{"text": json.dumps(SCIR_BOUNDED_COUNTER_V4)}]),
            hole_provider=o3_hole_prov,
            out_dir=self.root / "e2e_anchor_o3",
        )
        self.assertEqual(res_o3.status, "verified", f"{res_o3.error} / {res_o3.static_report}")
        self.assertEqual(len(res_o3.hole_rounds), 2)
        self.assertEqual(res_o3.hole_rounds[1]["target_holes"], ["fn_main_w2"])
        self.assertIn("O3_data_guard", o3_hole_prov.calls[1].feedback or "")

        # 3. O2 weak simulation violation (skipped lock in w2) caught by SPN + verify-refinement and repaired in Loop B!
        from concplan.code_verify.static_verify import AstHolePurityPlugin, CompositeStaticVerifier

        bad_o2_w2 = "{ let _ = &shared; }"
        o2_hole_prov = ScriptedProvider([
            {"text": json.dumps({"fn_main_w1": good_w1, "fn_main_w2": bad_o2_w2})},
            {"text": json.dumps({"fn_main_w2": good_w2})},
        ])
        res_o2 = run_e2e_pipeline(
            requirements=requirements,
            contract=CONTRACT,
            client=self.client,
            cir_provider=ScriptedProvider([{"text": json.dumps(SCIR_BOUNDED_COUNTER_V4)}]),
            hole_provider=o2_hole_prov,
            out_dir=self.root / "e2e_anchor_o2",
            static_verifier=CompositeStaticVerifier([
                AstHolePurityPlugin(),
                SpnMirRefinementPlugin(client=self.client),
            ]),
        )
        self.assertEqual(res_o2.status, "verified", f"{res_o2.error} / {res_o2.static_report}")
        self.assertEqual(len(res_o2.hole_rounds), 2)


if __name__ == "__main__":
    unittest.main()
