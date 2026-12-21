"""R1 tests for implementation refinement and code verification gaps (Section 3)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from concplan.code_verify.ast_purity import AstHolePurityPlugin
from concplan.code_verify.o3_data_guard import O3DataGuardPlugin
from concplan.code_verify.mir_refinement import SpnMirRefinementPlugin
from concplan.code_verify.verifier import CompositeStaticVerifier
from concplan.core.client import ConcirClient
from concplan.core.toolchain import find_concir_backend, find_spn
from concplan.workflow.build_stage import build_approved_plan, run_e2e_pipeline
from concplan.workflow.subtask_refiner import check_crate_compiles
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
        self.assertIsNotNone(self.concir_bin, "concverify binary required")
        self.spn_bin = find_spn()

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
            with mock.patch("concplan.workflow.subtask_refiner.subprocess.run", side_effect=FileNotFoundError("cargo")):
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

            # Retired mechanical mode fails cleanly with an explicit placeholder error.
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
            self.assertEqual(res_mech.status, "tool_error")
            self.assertIn("only 'anchor'", (res_mech.error or "").lower())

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
