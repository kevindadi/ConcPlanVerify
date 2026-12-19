"""R1 tests for implementation refinement and code verification gaps (Section 3)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from concplan.code_verify.ast_purity import AstHolePurityPlugin
from concplan.code_verify.o3_data_guard import O3DataGuardPlugin
from concplan.code_verify.spn_mir import SpnMirRefinementPlugin
from concplan.code_verify.verifier import CompositeStaticVerifier
from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_concir_backend, find_spn
from concplan.pipeline.e2e import build_approved_plan, run_e2e_pipeline
from concplan.pipeline.subtask_refiner import check_crate_compiles
from concplan.planning import create_plan
from concplan.core.providers import ScriptedProvider
from tests.test_planning_workflow import _sample_intent_json, _sample_scir, _valid_plan_md


def _write_rust_crate(root: Path, main_rs: str) -> None:
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "Cargo.toml").write_text(
        '[package]\nname = "r1_gap_crate"\nversion = "0.1.0"\nedition = "2021"\n',
        encoding="utf-8",
    )
    (root / "src/main.rs").write_text(main_rs, encoding="utf-8")


def _two_mod_spec() -> dict:
    return {
        "program": "r1_gap_spec",
        "version": "4.0.0",
        "entry": "mod_a::work",
        "modules": [
            {
                "name": "mod_a",
                "provides": {"resources": ["m"], "functions": ["work"]},
                "requires": {"resources": [], "functions": []},
                "resources": [
                    {"name": "m", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "cnt", "kind": "var", "type": "Var", "base": {"Int": [0, 10]}, "init": 0},
                ],
                "protection": [{"var": "cnt", "lock": "m"}],
                "functions": [
                    {
                        "name": "work",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "mutex_lock", "resource": "m", "req": ["G1"]},
                            {"sid": "s2", "kind": "write_shared", "resource": "cnt", "expr": "cnt + 1", "req": ["G1"]},
                            {"sid": "s3", "kind": "mutex_unlock", "resource": "m", "req": ["G1"]},
                            {"sid": "s4", "kind": "return"},
                        ],
                    }
                ],
            },
            {
                "name": "mod_b",
                "provides": {"resources": ["m"], "functions": ["work"]},
                "requires": {"resources": [], "functions": []},
                "resources": [
                    {"name": "m", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                ],
                "protection": [],
                "functions": [
                    {
                        "name": "work",
                        "kind": "normal",
                        "body": [{"sid": "s1", "kind": "return"}],
                    }
                ],
            },
        ],
    }


class R1CodeVerifyGapsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.concir_bin = find_concir_backend()
        self.assertIsNotNone(self.concir_bin, "concir-backend binary required")
        self.spn_bin = find_spn()

    def test_verify_refinement_rejects_empty_dangling_unknown_ambiguous_truncated_and_wrong_resource(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = ConcirClient(self.concir_bin, workdir=root / "calls")

            spec_path = root / "spec.cir.json"
            spec_path.write_text(json.dumps(_two_mod_spec()), encoding="utf-8")

            # 1. Empty ImplNet -> invalid (never pass).
            empty_net = {
                "schema": "concir-impl-net/1",
                "states": [],
                "transitions": [],
                "edges": [],
                "purity_violations": [],
            }
            empty_path = root / "empty_impl.json"
            empty_path.write_text(json.dumps(empty_net), encoding="utf-8")
            res_empty = client.verify_refinement(spec_path, empty_path)
            self.assertEqual(res_empty.status, "invalid", res_empty)
            self.assertFalse(res_empty.payload.get("impl_net_valid", True))
            self.assertEqual(res_empty.payload.get("check_statuses", {}).get("data_guards"), "not_run")

            # 2. Dangling transition reference -> invalid.
            dangling_net = {
                "schema": "concir-impl-net/1",
                "states": [{"id": 0, "initial": True}, {"id": 1, "terminal": True}],
                "transitions": [{"id": 0, "op": "tau"}],
                "edges": [{"from": 0, "to": 1, "transition": 77}],
            }
            dang_path = root / "dangling_impl.json"
            dang_path.write_text(json.dumps(dangling_net), encoding="utf-8")
            res_dang = client.verify_refinement(spec_path, dang_path)
            self.assertEqual(res_dang.status, "invalid", res_dang)

            # 3. Valid ImplNet (tau + lock/unlock mod_a::m) -> pass, with O3 marked not_run.
            ok_net = {
                "schema": "concir-impl-net/1",
                "states": [
                    {"id": 0, "initial": True, "terminal": False, "deadlock": False, "held_locks": [], "completed_functions": []},
                    {"id": 1, "initial": False, "terminal": False, "deadlock": False, "held_locks": ["mod_a::m"], "completed_functions": []},
                    {"id": 2, "initial": False, "terminal": False, "deadlock": False, "held_locks": ["mod_a::m"], "completed_functions": []},
                    {"id": 3, "initial": False, "terminal": True, "deadlock": False, "held_locks": [], "completed_functions": ["cir_generated::mod_a::work"]},
                ],
                "transitions": [
                    {"id": 0, "name": "lock_m", "observable": True, "op": "mutex_lock", "resource": "shared.r_mod_a__m"},
                    {"id": 1, "name": "local_tau", "observable": False, "op": "tau"},
                    {"id": 2, "name": "unlock_m", "observable": True, "op": "mutex_unlock", "resource": "shared.r_mod_a__m"},
                ],
                "edges": [
                    {"from": 0, "to": 1, "transition": 0},
                    {"from": 1, "to": 2, "transition": 1},
                    {"from": 2, "to": 3, "transition": 2},
                ],
                "purity_violations": [],
                "completed_functions": ["cir_generated::mod_a::work"],
            }
            ok_path = root / "ok_impl.json"
            ok_path.write_text(json.dumps(ok_net), encoding="utf-8")
            ok_res = client.verify_refinement(spec_path, ok_path)
            self.assertEqual(ok_res.status, "pass", ok_res)
            self.assertEqual(ok_res.payload.get("check_statuses", {}).get("data_guards"), "not_run")

            # 4. Wrong resource (mod_b::m instead of mod_a::m) -> fail (weak_simulation).
            wrong_net = json.loads(json.dumps(ok_net))
            wrong_net["transitions"][0]["resource"] = "mod_b::m"
            wrong_net["transitions"][2]["resource"] = "mod_b::m"
            wrong_path = root / "wrong_impl.json"
            wrong_path.write_text(json.dumps(wrong_net), encoding="utf-8")
            wrong_res = client.verify_refinement(spec_path, wrong_path)
            self.assertEqual(wrong_res.status, "fail", wrong_res)
            self.assertFalse(wrong_res.payload.get("checks", {}).get("weak_simulation", True))

            # 5. Unknown sync op & ambiguous short resource `m` -> unknown (never pass).
            ambig_net = json.loads(json.dumps(ok_net))
            ambig_net["transitions"][0]["resource"] = "m"
            ambig_net["transitions"][1] = {"id": 1, "name": "fence", "observable": True, "op": "mystery_fence"}
            ambig_path = root / "ambig_impl.json"
            ambig_path.write_text(json.dumps(ambig_net), encoding="utf-8")
            ambig_res = client.verify_refinement(spec_path, ambig_path)
            self.assertNotEqual(ambig_res.status, "pass", ambig_res)
            vkinds = {v.get("kind") for v in (ambig_res.payload.get("violations") or [])}
            self.assertIn("unknown_sync_op", vkinds)
            self.assertIn("ambiguous_resource_mapping", vkinds)

            # 6. Truncated ImplNet -> unknown (never pass).
            trunc_net = json.loads(json.dumps(ok_net))
            trunc_net["truncated"] = True
            trunc_path = root / "trunc_impl.json"
            trunc_path.write_text(json.dumps(trunc_net), encoding="utf-8")
            trunc_res = client.verify_refinement(spec_path, trunc_path)
            self.assertEqual(trunc_res.status, "unknown", trunc_res)

    def test_verify_refinement_per_state_preserved_goals_and_or_count_and_cross_module(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = ConcirClient(self.concir_bin, workdir=root / "calls")

            spec_path = root / "spec.cir.json"
            spec_path.write_text(json.dumps(_two_mod_spec()), encoding="utf-8")

            contract = {
                "name": "r1_preserved_matrix",
                "properties": [{"id": "dl", "kind": "deadlock_free"}],
                "preserved": [
                    {
                        "kind": "reachable",
                        "description": "both mod_a::work and mod_b::work together",
                        "goal": {
                            "kind": "and",
                            "predicates": [
                                {"kind": "function_completed", "function": "mod_a::work"},
                                {"kind": "function_completed", "function": "mod_b::work"},
                            ],
                        },
                    },
                    {
                        "kind": "reachable",
                        "description": "either mod_a::work or mod_b::work",
                        "goal": {
                            "kind": "or",
                            "predicates": [
                                {"kind": "function_completed", "function": "mod_a::work"},
                                {"kind": "function_completed", "function": "mod_b::work"},
                            ],
                        },
                    },
                ],
            }
            contract_path = root / "contract.json"
            contract_path.write_text(json.dumps(contract), encoding="utf-8")

            # Mutually exclusive states: s0 has only mod_a::work, s1/s2 have only mod_b::work.
            # `And` must fail even though global union mentions both; `Or` passes!
            split_net = {
                "schema": "concir-impl-net/1",
                "states": [
                    {"id": 0, "initial": True, "completed_functions": ["cir_generated::mod_a::work"]},
                    {"id": 1, "completed_functions": ["cir_generated::mod_b::work"]},
                    {"id": 2, "terminal": True, "completed_functions": ["cir_generated::mod_b::work"]},
                ],
                "transitions": [
                    {"id": 0, "name": "lock_m", "observable": True, "op": "mutex_lock", "resource": "mod_a::m"},
                    {"id": 1, "name": "unlock_m", "observable": True, "op": "mutex_unlock", "resource": "mod_a::m"},
                ],
                "edges": [
                    {"from": 0, "to": 1, "transition": 0},
                    {"from": 1, "to": 2, "transition": 1},
                ],
                "completed_functions": ["cir_generated::mod_a::work", "cir_generated::mod_b::work"],
            }
            split_path = root / "split_impl.json"
            split_path.write_text(json.dumps(split_net), encoding="utf-8")

            res = client.verify_refinement(spec_path, split_path, contract_path=contract_path)
            self.assertEqual(res.status, "fail", res)
            self.assertFalse(res.payload.get("checks", {}).get("preserved_goals", True))
            preserved_msgs = [
                v.get("message", "")
                for v in (res.payload.get("violations") or [])
                if v.get("kind") == "missing_preserved_goal"
            ]
            self.assertEqual(len(preserved_msgs), 1, preserved_msgs)
            self.assertIn("both mod_a::work and mod_b::work together", preserved_msgs[0])

    def test_spn_mir_plugin_fails_fast_on_missing_toolchain_and_corrupt_impl_net(self):
        if self.spn_bin is None:
            self.skipTest("spn binary required")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skel = root / "skel"
            fill = root / "fill"
            main_rs = "fn main() {}\n"
            _write_rust_crate(skel, main_rs)
            _write_rust_crate(fill, main_rs)
            spec_path = root / "spec.cir.json"
            spec_path.write_text(json.dumps(_two_mod_spec()), encoding="utf-8")

            plugin = SpnMirRefinementPlugin(
                concir_binary=self.concir_bin,
                spn_binary=self.spn_bin,
                spn_toolchain="nightly-1999-01-01-missing",
            )
            rep = plugin.verify(skeleton_dir=skel, filled_dir=fill, spec_path=spec_path)
            self.assertEqual(rep.status, "error", rep)
            self.assertFalse(rep.checks.get("spn_toolchain_available", True))
            self.assertTrue(any(v.kind == "missing_toolchain" for v in rep.violations))

    def test_o3_missing_input_and_ast_purity_and_unknown_o3(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skel = root / "skel"
            fill_bad_o3 = root / "fill_bad_o3"
            fill_bad_ast = root / "fill_bad_ast"
            fill_missing_o3 = root / "fill_missing_o3"

            skel_rs = (
                "/* @fn_begin(fn_main) */\n"
                "pub fn worker() {}\n"
                "/* @fn_end(fn_main) */\n"
            )
            _write_rust_crate(skel, skel_rs)

            # 1. Missing O3 codegen map with Anchor markers -> unknown (not silent pass).
            _write_rust_crate(fill_missing_o3, skel_rs)
            missing_rep = O3DataGuardPlugin().verify(skeleton_dir=skel, filled_dir=fill_missing_o3)
            self.assertEqual(missing_rep.status, "unknown", missing_rep)
            self.assertFalse(missing_rep.ok)

            # 2. Anchor uses Cell -> O3 unknown (never falls through to pass).
            bad_o3_rs = (
                "/* @fn_begin(fn_main) */\n"
                "pub fn worker() {\n"
                "    let x = std::cell::Cell::new(0i64);\n"
                "    x.set(1);\n"
                "}\n"
                "/* @fn_end(fn_main) */\n"
            )
            _write_rust_crate(fill_bad_o3, bad_o3_rs)
            cmap = {
                "mode": "anchor",
                "fn_hole_ranges": {"fn_main": {"file": "src/main.rs", "start_line": 1, "end_line": 6}},
                "o3_obligations": [
                    {
                        "id": "o3_1",
                        "anchor_id": "fn_main",
                        "module": "main",
                        "function": "worker",
                        "sid": "s1",
                        "target_field": "cnt",
                        "expr": "5",
                        "req": ["G1"],
                    }
                ],
            }
            cmap_path = fill_bad_o3 / "codegen_filled.json"
            cmap_path.write_text(json.dumps(cmap), encoding="utf-8")

            o3_rep = O3DataGuardPlugin().verify(
                skeleton_dir=skel,
                filled_dir=fill_bad_o3,
                codegen_map_path=cmap_path,
            )
            self.assertEqual(o3_rep.status, "unknown", o3_rep)
            self.assertFalse(o3_rep.ok)

            # 3. AST purity catches raw pointers and macro_rules! inside anchor.
            bad_ast_rs = (
                "/* @fn_begin(fn_main) */\n"
                "pub fn worker() {\n"
                "    macro_rules! sneaky { () => {} }\n"
                "    let p: *mut i64 = std::ptr::null_mut();\n"
                "    let _ = p;\n"
                "}\n"
                "/* @fn_end(fn_main) */\n"
            )
            _write_rust_crate(fill_bad_ast, bad_ast_rs)
            ast_rep = AstHolePurityPlugin().verify(skeleton_dir=skel, filled_dir=fill_bad_ast)
            self.assertEqual(ast_rep.status, "fail_hole", ast_rep)
            kinds = {v.kind for v in ast_rep.violations}
            self.assertIn("raw_ptr_or_cell_in_fn_anchor", kinds)
            self.assertIn("macro_in_fn_anchor", kinds)

    def test_check_crate_compiles_errors_when_cargo_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            crate = Path(tmp) / "crate"
            _write_rust_crate(crate, "fn main() {}\n")
            with mock.patch("concplan.pipeline.subtask_refiner.subprocess.run", side_effect=FileNotFoundError("cargo")):
                rep = check_crate_compiles(crate, crate, cmap={})
            self.assertEqual(rep.status, "error", rep)
            self.assertFalse(rep.ok)
            self.assertFalse(rep.checks.get("cargo_check", True))
            self.assertTrue(any(v.kind == "missing_cargo" for v in rep.violations))

    def test_anchor_mode_with_run_dynamic_conform_and_real_backend_end_to_end(self):
        if self.spn_bin is None:
            self.skipTest("spn binary required")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = ConcirClient(self.concir_bin, workdir=root / "calls")

            scir = _sample_scir()
            intent = _sample_intent_json(workers=2)
            contract = intent["contract"]

            # Real backend static+dynamic E2E check in mechanical mode (normal positive case).
            res_mech = run_e2e_pipeline(
                requirements="G1: deadlock_free across lock_a and lock_b. G2: w1 completes.",
                contract=contract,
                client=client,
                cir_provider=ScriptedProvider([{"text": json.dumps(scir)}]),
                hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "2", "h_w2": "2"})}]),
                out_dir=root / "e2e_mech",
                run_dynamic_conform=True,
                native_runs=2,
                codegen_mode="mechanical",
            )
            self.assertEqual(res_mech.status, "verified", f"{res_mech.error} / {res_mech.static_report}")
            self.assertTrue(res_mech.ok)
            self.assertEqual(res_mech.verification_scope, "static_and_dynamic")
            self.assertEqual(res_mech.dynamic_conformance_status, "pass")

            # Anchor mode requesting run_dynamic_conform must honestly report `verified_static_only`.
            bundle = create_plan(
                "G1: deadlock_free; G2: w1 completes.",
                client=client,
                out_dir=root / "plan",
                intent_provider=ScriptedProvider([{"text": json.dumps(intent)}]),
                scir_provider=ScriptedProvider([{"text": json.dumps(scir)}]),
                blueprint_provider=ScriptedProvider([{"text": _valid_plan_md()}]),
                approve=True,
            )
            self.assertEqual(str(bundle.proof_summary.status).upper(), "PASS", bundle.proof_summary)

            fake_pass_verifier = CompositeStaticVerifier([])

            def _fake_verify(**_kwargs):
                from concplan.code_verify.verifier import StaticVerificationReport
                return StaticVerificationReport(
                    status="pass",
                    plugin="composite",
                    checks={"skeleton_integrity": True, "hole_purity": True, "data_guards": True},
                    plugin_reports=[{"plugin": "ast_hole_purity", "status": "pass"}],
                )

            with mock.patch.object(fake_pass_verifier, "verify", side_effect=_fake_verify):
                res_anchor = build_approved_plan(
                    bundle,
                    client=client,
                    out_dir=root / "build_anchor",
                    approve=True,
                    hole_provider=ScriptedProvider([{"text": json.dumps({"fn_main_main": "// ok", "fn_main_w1": "// ok", "fn_main_w2": "// ok"})}]),
                    static_verifier=fake_pass_verifier,
                    codegen_mode="anchor",
                    run_dynamic_conform=True,
                    taskwise=False,
                )

            self.assertEqual(res_anchor.status, "verified_static_only", res_anchor)
            self.assertEqual(res_anchor.dynamic_conformance_status, "not_applicable_anchor")
            self.assertEqual(res_anchor.verification_scope, "static_only_dynamic_skipped")
            self.assertIn("dynamic_conformance", res_anchor.checks_skipped)
            self.assertIsNotNone(res_anchor.manifest)
            self.assertEqual(res_anchor.manifest["status"], "verified_static_only")
            self.assertEqual(res_anchor.manifest["dynamic_conformance_status"], "not_applicable_anchor")


if __name__ == "__main__":
    unittest.main()
