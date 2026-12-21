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
from concplan.pipeline.e2e import build_approved_plan
from concplan.planning import PlanBundle, approve_plan, create_plan, diff_intent_contracts, revise_plan
from tests._helpers import real_binary
from tests.test_planning_workflow import _sample_intent_json, _sample_scir, _valid_plan_md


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
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty_jsonl = root / "empty.jsonl"
            empty_jsonl.write_text("", encoding="utf-8")
            valid_jsonl = root / "valid.jsonl"
            valid_jsonl.write_text('{"sid":"s1"}\n', encoding="utf-8")
            spec_p = root / "spec.json"
            spec_p.write_text("{}", encoding="utf-8")

            def _mock_conform(_prog, tp):
                if Path(tp).stat().st_size == 0:
                    return {"status": "empty_trace", "coverage": {"sids_seen": 0, "sids_total": 4}}
                return {"status": "conformant", "coverage": {"sids_seen": 4, "sids_total": 4}}

            tr_empty = dynamic.TraceRun("native", 0, str(empty_jsonl), False, 0, 1)
            agg_empty = dynamic.conform_all(
                spec_p,
                [tr_empty],
                conform_runner=_mock_conform,
                planned_native_runs=1,
                planned_miri_seeds=0,
            )
            self.assertFalse(agg_empty["passed"], agg_empty)
            self.assertEqual(agg_empty["conformant"], 0, agg_empty)
            self.assertGreater(agg_empty["empty_trace"], 0, agg_empty)

            tr0 = dynamic.TraceRun("native", 0, str(valid_jsonl), False, 0, 1)
            tr1 = dynamic.TraceRun("native", 1, str(valid_jsonl), False, 0, 1)

            rep_dup = dynamic.conform_all(spec_p, [tr0, tr0], conform_runner=_mock_conform, planned_native_runs=2, planned_miri_seeds=0)
            self.assertFalse(rep_dup["passed"], rep_dup)
            self.assertGreater(rep_dup["duplicate_run"], 0, rep_dup)

            rep_kind = dynamic.conform_all(spec_p, [tr0], conform_runner=_mock_conform, planned_native_runs=0, planned_miri_seeds=1)
            self.assertFalse(rep_kind["passed"], rep_kind)
            self.assertGreater(rep_kind["wrong_kind"], 0, rep_kind)

            rep_exit = dynamic.conform_all(
                spec_p, [replace(tr0, exit_code=101)], conform_runner=_mock_conform, planned_native_runs=1, planned_miri_seeds=0
            )
            self.assertFalse(rep_exit["passed"], rep_exit)
            self.assertGreater(rep_exit["nonzero_exit"], 0, rep_exit)

            rep_same_seq = dynamic.conform_all(
                spec_p, [tr0, tr1], conform_runner=_mock_conform, planned_native_runs=2, planned_miri_seeds=0
            )
            self.assertTrue(rep_same_seq["passed"], rep_same_seq)


if __name__ == "__main__":
    unittest.main()
