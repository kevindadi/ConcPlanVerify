"""R3 P0-3 regression tests: planning gates, impl attribution/modular aggregation & dynamic traces."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from concplan.code_verify import dynamic
from concplan.code_verify.spn_mir import SpnMirRefinementPlugin
from concplan.code_verify.verifier import StaticVerificationReport
from concplan.core.concir_client import ConcirClient
from concplan.core.providers import ScriptedProvider
from concplan.core.toolchain import find_spn
from concplan.pipeline.e2e import build_approved_plan, run_e2e_pipeline
from concplan.planning import PlanBundle, approve_plan, create_plan, diff_intent_contracts, revise_plan
from tests._helpers import real_binary
from tests.test_planning_workflow import _sample_intent_json, _sample_scir, _valid_plan_md
from tests.test_r2_dynamic_conformance import R2DynamicConformanceTests
from tests.test_r2_impl_refinement import _export_real_spn_impl_net, _split_lock_model_and_net


def _sample_lock_order_intent_raw() -> dict:
    contract = {
        "name": "task_lock_order",
        "properties": [
            {"id": "G1", "kind": "deadlock_free", "req": ["G1"]},
            {
                "id": "G2",
                "kind": "always_reachable",
                "goal": {"kind": "function_completed", "function": "main::w1"},
                "non_vacuous": True,
                "req": ["G2"],
            },
            {
                "id": "G3",
                "kind": "before_completion",
                "witness": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                "completion": {"kind": "function_completed", "function": "main::w1"},
                "req": ["G3"],
            },
            {
                "id": "G4",
                "kind": "before_completion",
                "witness": {"kind": "holds_all", "function": "main::w2", "resources": ["main::a", "main::b"]},
                "completion": {"kind": "function_completed", "function": "main::w2"},
                "req": ["G4"],
            },
        ],
    }
    return {
        "title": "Two-worker ordered joint transfer",
        "summary": "Workers w1 and w2 each acquire mutexes a and b simultaneously before completion without deadlock.",
        "goals": [
            {"id": "G1", "category": "safety", "verifiable": True, "description": "Deadlock-free execution"},
            {"id": "G2", "category": "liveness", "verifiable": True, "description": "w1 always reaches completion"},
            {"id": "G3", "category": "safety", "verifiable": True, "description": "w1 acquires a and b jointly before completion"},
            {"id": "G4", "category": "safety", "verifiable": True, "description": "w2 acquires a and b jointly before completion"},
        ],
        "assumptions": [
            {"id": "A1", "dimension": "threads", "assumption": "Two bounded workers w1 and w2", "kind": "verification_bound"},
        ],
        "scope": {"out_of_scope": [], "assumptions": ["Two workers w1 and w2"]},
        "entities": {
            "roles": ["main::w1", "main::w2"],
            "resources": ["main::a", "main::b"],
            "resource_specs": [
                {"name": "main::a", "kind": "Mutex", "mode": "Sync"},
                {"name": "main::b", "kind": "Mutex", "mode": "Sync"},
            ],
            "domain_types": [],
        },
        "subtasks": [
            {"id": "T1", "name": "w1", "kind": "concurrent_role", "title": "Worker 1", "module": "main", "target_functions": ["main::w1"], "goals": ["G1", "G2", "G3"]},
            {"id": "T2", "name": "w2", "kind": "concurrent_role", "title": "Worker 2", "module": "main", "target_functions": ["main::w2"], "goals": ["G1", "G4"]},
        ],
        "requirement_mappings": [
            {"clause_id": "G1", "contract_property_id": "G1", "scir_targets": ["main::w1", "main::w2"]},
            {"clause_id": "G2", "contract_property_id": "G2", "scir_targets": ["main::w1"]},
            {"clause_id": "G3", "contract_property_id": "G3", "scir_targets": ["main::w1"]},
            {"clause_id": "G4", "contract_property_id": "G4", "scir_targets": ["main::w2"]},
        ],
        "contract": contract,
    }


class R3PlanImplAndDynamicGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concir-backend binary required")
        cls.spn_bin = find_spn()

    def test_diff_catches_non_vacuous_drop_cross_module_worker_swap_and_dangling_scir_target(self) -> None:
        s = _sample_intent_json(workers=2)
        s["contract"]["properties"][1]["non_vacuous"] = True
        drop_nv = copy.deepcopy(s)
        drop_nv["contract"]["properties"][1]["non_vacuous"] = False
        d_nv = diff_intent_contracts(s, drop_nv)
        self.assertFalse(d_nv.preserves_requirements)

        # Explicitly false non_vacuous vs omitted (defaults to False for raw ctl/ltl, True for always_reachable).
        t = _sample_lock_order_intent_raw()
        swap_mod = copy.deepcopy(t)
        swap_mod["entities"]["roles"][1] = "other::w2"
        swap_mod["subtasks"][1].update(module="other", target_functions=["other::w2"])
        d_swap = diff_intent_contracts(t, swap_mod)
        self.assertFalse(d_swap.preserves_requirements)

        # Dangling scir_targets not present in entities.roles / subtasks -> rejected.
        dangling_scir = copy.deepcopy(t)
        dangling_scir["requirement_mappings"][0]["scir_targets"] = ["main::w1", "main::ghost_fn"]
        self.assertFalse(diff_intent_contracts(t, dangling_scir).preserves_requirements)

        # Preserving positives still pass: key order, role/resource reordering, search budget tuning.
        equiv = copy.deepcopy(s)
        equiv["entities"]["roles"] = list(reversed(equiv["entities"]["roles"]))
        equiv["contract"]["bounds"] = {"max_states": 50000, "max_depth": 120}
        self.assertTrue(diff_intent_contracts(s, equiv).preserves_requirements)

    def test_unattended_rejects_requirement_change_and_baseline_hash_protects_against_tampering(self) -> None:
        s = _sample_intent_json(workers=2)
        s["contract"]["properties"][1] = {
            "id": "p_live",
            "kind": "always_reachable",
            "goal": {"kind": "function_completed", "function": "main::w1"},
            "req": ["G2"],
        }
        weak = copy.deepcopy(s)
        weak["contract"]["properties"][1]["kind"] = "reachability"

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cl = ConcirClient(self.binary, workdir=root / "calls")

            def _args(name: str, intent_obj: dict, *, unattended: bool = True, approve: bool = True) -> dict:
                return {
                    "client": cl,
                    "out_dir": root / name,
                    "approve": approve,
                    "unattended": unattended,
                    "intent_provider": ScriptedProvider([{"text": json.dumps(intent_obj)}]),
                    "scir_provider": ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                    "blueprint_provider": ScriptedProvider([{"text": _valid_plan_md()}]),
                }

            base = create_plan("Two workers transfer safely.", **_args("base", s, unattended=True, approve=True))
            # Unattended mode must never record "user_explicit".
            self.assertNotEqual(base.approval_source, "user_explicit")

            # Conflicting unattended + allow_requirement_change must raise ValueError (or refuse approval).
            with self.assertRaises(ValueError):
                revise_plan(base, "weaken", allow_requirement_change=True, **_args("conflict", weak, unattended=True, approve=True))

            # Tampering authorized_intent in memory MUST invalidate hash and block revise_plan & build_approved_plan.
            tampered = PlanBundle.load(root / "base")
            tampered.authorized_intent = copy.deepcopy(weak)
            self.assertNotEqual(tampered.compute_hash(), tampered.plan_hash)
            with self.assertRaises(ValueError):
                revise_plan(tampered, "retry", **_args("tampered_rev", weak))

            # Mutating authorized_intent on disk also blocks approve_plan & build_approved_plan.
            bundle_path = root / "base" / "plan_bundle.json"
            disk_raw = json.loads(bundle_path.read_text(encoding="utf-8"))
            disk_raw["authorized_intent"] = copy.deepcopy(weak)
            bundle_path.write_text(json.dumps(disk_raw, indent=2), encoding="utf-8")
            with self.assertRaises(ValueError):
                approve_plan(root / "base")
            res_blocked = build_approved_plan(
                root / "base",
                client=cl,
                out_dir=root / "build_tampered",
                hole_provider=ScriptedProvider([{"text": "{}"}]),
            )
            self.assertEqual(res_blocked.status, "failed")

    def test_impl_net_no_synthetic_instance_duplicate_instance_and_real_multi_instance_spn(self) -> None:
        _, net = _split_lock_model_and_net()
        spec = {
            "program": "rust_eval",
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
        net["states"][-1]["completed_functions"] = ["main::w1"]
        for tr in net["transitions"]:
            tr["fn_def_path"] = "main::w1"
        contract = {
            "name": "inst_check",
            "properties": [{"id": "dl", "kind": "deadlock_free"}],
            "preserved": [{
                "kind": "reachable",
                "description": "joint",
                "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
            }],
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cl = ConcirClient(self.binary, workdir=root / "work")
            sp = root / "spec.json"
            cp = root / "contract.json"
            sp.write_text(json.dumps(spec), encoding="utf-8")
            cp.write_text(json.dumps(contract), encoding="utf-8")

            # 1) Explicit split -> fail; explicit joint -> pass; explicit incomplete -> unknown.
            for label, holders, incomplete, exp in [
                (
                    "explicit_split",
                    [
                        {"instance_id": "i1", "function": "main::w1", "held_locks": ["main::a"]},
                        {"instance_id": "i2", "function": "main::w1", "held_locks": ["main::b"]},
                    ],
                    None,
                    "fail",
                ),
                (
                    "explicit_joint",
                    [{"instance_id": "i1", "function": "main::w1", "held_locks": ["main::a", "main::b"]}],
                    None,
                    "pass",
                ),
                (
                    "explicit_incomplete",
                    None,
                    False,
                    "unknown",
                ),
                (
                    "missing_instance_data",
                    None,
                    None,
                    "unknown",
                ),
                (
                    "same_instance_two_rows",
                    [
                        {"instance_id": "i1", "function": "main::w1", "held_locks": ["main::a"]},
                        {"instance_id": "i1", "function": "main::w1", "held_locks": ["main::b"]},
                    ],
                    None,
                    "invalid",
                ),
            ]:
                n = copy.deepcopy(net)
                if incomplete is not None:
                    n["lock_attribution_complete"] = incomplete
                if holders is not None:
                    n["states"][2]["lock_holders"] = holders
                p = root / f"{label}.json"
                p.write_text(json.dumps(n), encoding="utf-8")
                res = cl.verify_refinement(sp, p, contract_path=cp)
                self.assertEqual(res.status, exp, f"{label}: {res.payload}")

            # 2) Real multi-instance same-function SPN extraction -> lock_attribution_complete=False -> UNKNOWN.
            if self.spn_bin is not None:
                rust_two_w1 = """
use std::sync::{Arc, Mutex};
struct S { a: Mutex<()>, b: Mutex<()> }
fn w1(s: Arc<S>, take_a: bool) {
    if take_a { let _a = s.a.lock().unwrap(); }
    else { let _b = s.b.lock().unwrap(); }
}
fn main() {
    let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) });
    let s1 = Arc::clone(&s);
    let s2 = Arc::clone(&s);
    let h1 = std::thread::spawn(move || w1(s1, true));
    let h2 = std::thread::spawn(move || w1(s2, false));
    h1.join().unwrap();
    h2.join().unwrap();
}
"""
                real_multi = _export_real_spn_impl_net(self.spn_bin, root / "multi_spn", rust_two_w1)
                self.assertFalse(real_multi.get("lock_attribution_complete", True), real_multi)
                mp = root / "real_multi.json"
                mp.write_text(json.dumps(real_multi), encoding="utf-8")
                # Align spec model with rust_two_w1 (both concurrent instances choose lock a or lock b
                # depending on boolean flag) so weak_simulation passes and outcome="unknown" isolates
                # multi-instance uncolored PT-net ambiguity on holds_all(w1, [a, b]).
                spec_multi = {
                    "program": "rust_two_w1_spec",
                    "version": "4.0.0",
                    "entry": "main::main",
                    "modules": [{
                        "name": "main",
                        "resources": [
                            {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                            {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                            {"name": "flag", "kind": "var", "type": "Var", "base": "Bool", "init": True},
                        ],
                        "functions": [
                            {
                                "name": "main",
                                "kind": "normal",
                                "body": [
                                    {"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"},
                                    {"sid": "s2", "kind": "spawn", "func": "w1", "handle": "h2"},
                                    {"sid": "s3", "kind": "write_shared", "resource": "flag", "expr": "false"},
                                    {"sid": "s4", "kind": "write_shared", "resource": "flag", "expr": "true"},
                                    {"sid": "s5", "kind": "write_shared", "resource": "flag", "expr": "false"},
                                    {"sid": "s6", "kind": "join", "handle": "h1"},
                                    {"sid": "s7", "kind": "join", "handle": "h2"},
                                    {"sid": "s8", "kind": "return"},
                                ],
                            },
                            {
                                "name": "w1",
                                "kind": "normal",
                                "body": [
                                    {"sid": "s1", "kind": "branch", "cond": "flag == true", "then": "s2", "else": "s5"},
                                    {"sid": "s2", "kind": "mutex_lock", "resource": "a"},
                                    {"sid": "s3", "kind": "mutex_unlock", "resource": "a"},
                                    {"sid": "s4", "kind": "goto", "target": "s8"},
                                    {"sid": "s5", "kind": "mutex_lock", "resource": "b"},
                                    {"sid": "s6", "kind": "mutex_unlock", "resource": "b"},
                                    {"sid": "s7", "kind": "goto", "target": "s8"},
                                    {"sid": "s8", "kind": "return"},
                                ],
                            },
                        ],
                    }],
                }
                sp_multi = root / "spec_multi.json"
                sp_multi.write_text(json.dumps(spec_multi), encoding="utf-8")
                res_multi = cl.verify_refinement(sp_multi, mp, contract_path=cp)
                self.assertEqual(res_multi.status, "unknown", res_multi.payload)
                self.assertEqual(res_multi.payload["check_statuses"]["weak_simulation"], "pass", res_multi.payload)
                self.assertEqual(res_multi.payload["check_statuses"]["preserved_goals"], "unknown", res_multi.payload)
                self.assertTrue(
                    any("uncolored_multi_instance_lock_ambiguity" in w for w in res_multi.payload.get("extraction_warnings", [])),
                    res_multi.payload,
                )

    def test_modular_spn_propagates_global_summary_unknown_error_and_partial_scope(self) -> None:
        spec = {
            "program": "mod_check",
            "version": "4.0.0",
            "entry": "first::main",
            "modules": [
                {"name": "first", "resources": [], "functions": [{"name": "main", "kind": "normal", "body": [{"sid": "s1", "kind": "return"}]}]},
                {"name": "second", "resources": [], "functions": []},
            ],
        }
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp = root / "spec.json"
            cmap = root / "cmap.json"
            sp.write_text(json.dumps(spec), encoding="utf-8")
            cmap.write_text("{}", encoding="utf-8")

            good = StaticVerificationReport(status="pass", plugin="fixture")
            for kind, summary_status, exp_plugin_status, exp_global_flag in [
                ("semantic", "pass", "pass", True),
                ("semantic", "fail", "fail_refinement", False),
                ("semantic", "unknown", "unknown", False),
                ("error", "tool_error", "error", None),
            ]:
                mock_client = mock.Mock()
                mock_client.summarize.return_value = SimpleNamespace(
                    kind=kind, status=summary_status, payload={}, error="summary failed" if kind == "error" else None
                )
                plug = SpnMirRefinementPlugin(client=mock_client, modular=True)
                with mock.patch.object(SpnMirRefinementPlugin, "_run_spn_and_refinement", return_value=good):
                    rep = plug.verify(skeleton_dir=root, filled_dir=root, spec_path=sp, codegen_map_path=cmap)
                self.assertEqual(rep.status, exp_plugin_status, (kind, summary_status, rep))
                self.assertEqual(rep.checks.get("global_lock_order_acyclic"), exp_global_flag)

            # Partial focus_modules subset must mark partial scope explicitly!
            mock_client2 = mock.Mock()
            mock_client2.summarize.return_value = SimpleNamespace(kind="semantic", status="pass", payload={}, error=None)
            plug_partial = SpnMirRefinementPlugin(client=mock_client2, modular=True, focus_modules=["first"])
            with mock.patch.object(SpnMirRefinementPlugin, "_run_spn_and_refinement", return_value=good):
                rep_part = plug_partial.verify(skeleton_dir=root, filled_dir=root, spec_path=sp, codegen_map_path=cmap)
            self.assertEqual(rep_part.metadata.get("verification_scope"), "partial_modules")
            self.assertFalse(rep_part.metadata.get("is_global_verdict"))
            self.assertEqual(rep_part.metadata.get("unchecked_modules"), ["second"])

    def test_dynamic_and_native_reject_empty_jsonl_repeated_index_wrong_kind_and_nonzero_exit(self) -> None:
        from tests.test_r2_impl_refinement import _split_lock_model_and_net

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_jsonl = root / "empty.jsonl"
            empty_jsonl.write_text("", encoding="utf-8")
            spec_p = root / "spec.json"
            spec_p.write_text(json.dumps(_split_lock_model_and_net()[0]), encoding="utf-8")

            tr_empty = dynamic.TraceRun("native", 0, str(empty_jsonl), False, 0, 1)
            agg_empty = dynamic.conform_all(
                spec_p,
                [tr_empty],
                binary=self.binary,
                planned_native_runs=1,
                planned_miri_seeds=0,
            )
            self.assertFalse(agg_empty["passed"], agg_empty)
            self.assertEqual(agg_empty["conformant"], 0, agg_empty)
            self.assertGreater(agg_empty["empty_trace"], 0, agg_empty)

            e2e_empty = R2DynamicConformanceTests()._run_mechanical_mock(traces=[tr_empty])
            self.assertNotEqual(e2e_empty.status, "verified", e2e_empty)
            self.assertNotEqual(e2e_empty.dynamic_conformance_status, "pass", e2e_empty)

            # Real native mechanical execution + metadata tamperings (repeated-index, wrong-kind, nonzero-exit)
            saved = []
            real_conform = dynamic.conform_all

            def _observe(program, traces, **kwargs):
                saved.append((program, traces))
                return real_conform(program, traces, **kwargs)

            with mock.patch("concplan.pipeline.e2e.conform_all", side_effect=_observe):
                ok = run_e2e_pipeline(
                    requirements="G1: deadlock_free across lock_a and lock_b. G2: w1 completes.",
                    contract=_sample_intent_json(workers=2)["contract"],
                    client=ConcirClient(self.binary, workdir=root / "calls"),
                    cir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                    hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "2", "h_w2": "2"})}]),
                    out_dir=root / "native_ok",
                    run_dynamic_conform=True,
                    native_runs=2,
                    miri_seeds=0,
                    codegen_mode="mechanical",
                    max_escalations=0,
                )
            self.assertEqual(ok.status, "verified", ok.error)
            self.assertEqual(ok.dynamic_conformance_status, "pass")
            program, runs = saved[0]
            tr0 = runs[0]
            tr1 = runs[1]

            # Repeated index [tr0, tr0] MUST be rejected (not passed!).
            rep_dup = real_conform(program, [tr0, tr0], binary=self.binary, planned_native_runs=2, planned_miri_seeds=0)
            self.assertFalse(rep_dup["passed"], rep_dup)
            self.assertGreater(rep_dup["duplicate_run"], 0, rep_dup)

            # Wrong kind (native substituted for planned miri) MUST be rejected.
            rep_kind = real_conform(program, [tr0], binary=self.binary, planned_native_runs=0, planned_miri_seeds=1)
            self.assertFalse(rep_kind["passed"], rep_kind)
            self.assertGreater(rep_kind["wrong_kind"], 0, rep_kind)

            # Nonzero exit code (exit_code=101) MUST be rejected.
            rep_exit = real_conform(
                program, [replace(tr0, exit_code=101)], binary=self.binary, planned_native_runs=1, planned_miri_seeds=0
            )
            self.assertFalse(rep_exit["passed"], rep_exit)
            self.assertGreater(rep_exit["nonzero_exit"], 0, rep_exit)

            # Independent executions producing identical JSONL sequences MUST still be accepted cleanly.
            t_dup_content = root / "dup_seq_1.jsonl"
            t_dup_content.write_text(Path(tr0.trace_path).read_text(encoding="utf-8"), encoding="utf-8")
            tr1_diff_file = replace(tr1, trace_path=str(t_dup_content))
            rep_same_seq = real_conform(
                program, [tr0, tr1_diff_file], binary=self.binary, planned_native_runs=2, planned_miri_seeds=0
            )
            self.assertTrue(rep_same_seq["passed"], rep_same_seq)


if __name__ == "__main__":
    unittest.main()
