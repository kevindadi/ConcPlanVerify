"""R4 P0-1 regression tests: CIR/Rust completion semantics, real Rust task_lock_order contrast, and tri-valued ImplNet."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_concir_backend, find_spn
from concplan.eval.frozen_evaluator import FrozenEvaluationSpec
from concplan.eval.offline_runner import _task_fixtures, run_rust_task_lock_order_contrast


def _minimal_spec() -> dict:
    return {
        "program": "tri_spec",
        "version": "4.0.0",
        "entry": "main::main",
        "modules": [
            {
                "name": "main",
                "resources": [
                    {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                ],
                "functions": [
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
                    {
                        "name": "main",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"},
                            {"sid": "s2", "kind": "join", "handle": "h1"},
                            {"sid": "s3", "kind": "return"},
                        ],
                    },
                ],
            }
        ],
    }


def _verify_ref(client: ConcirClient, spec: dict, impl_net: dict, contract: dict) -> dict:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        sp = root / "spec.json"
        im = root / "impl.json"
        ct = root / "contract.json"
        out = root / "ref.json"
        sp.write_text(json.dumps(spec), encoding="utf-8")
        im.write_text(json.dumps(impl_net), encoding="utf-8")
        ct.write_text(json.dumps(contract), encoding="utf-8")
        res = client.verify_refinement(sp, im, contract_path=ct, out_path=out)
        return res.payload or {}


def _obs_by_id(report: dict) -> dict[str, dict]:
    return {str(o["id"]): o for o in (report.get("obligation_results") or [])}


class TestR4CompletionAndTriValuedImpl(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        binary = find_concir_backend()
        if binary is None:
            raise unittest.SkipTest("concir-backend binary unavailable")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.client = ConcirClient(binary, workdir=Path(cls._tmp.name) / "calls")
        cls.spn = find_spn()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_real_rust_task_lock_order_contrast_all_variants(self) -> None:
        if self.spn is None:
            self.skipTest("spn binary unavailable")
        with tempfile.TemporaryDirectory() as td:
            out = run_rust_task_lock_order_contrast(
                client=self.client,
                spn_binary=self.spn,
                out_dir=Path(td),
            )
        vs = out["variants"]

        both = vs["both"]
        self.assertEqual(both["rc"], 1.0)
        self.assertEqual(both["rf"], 1.0)
        self.assertEqual(
            both["clause_statuses"],
            {"G1": "pass", "G2": "pass", "G3": "pass", "G4": "pass"},
        )
        self.assertEqual(
            both["extraction_completeness"]["completion_semantics"],
            "return_transition_and_end_place/1",
        )
        g2_ob = _obs_by_id(both["refinement_report"])["G2"]
        self.assertEqual(g2_ob["status"], "pass")
        self.assertIsNotNone(g2_ob["backward_reachable_product_states"])
        self.assertEqual(
            g2_ob["backward_reachable_product_states"],
            g2_ob["total_product_states"],
        )
        self.assertIn("backward_bfs", g2_ob["evidence_ref"])
        self.assertNotEqual(g2_ob["evidence_ref"], "impl_states")
        self.assertTrue(len(g2_ob["witness_states"]) > 0)
        # Separated outputs present alongside legacy top-level keys.
        self.assertIn("clause_evaluation", both)
        self.assertIn("refinement_simulation", both)
        self.assertIn("extraction_completeness", both)

        early = vs["early_unlock_w1"]
        self.assertEqual(early["rf"], 0.75)
        self.assertEqual(
            early["clause_statuses"],
            {"G1": "pass", "G2": "pass", "G3": "fail", "G4": "pass"},
        )

        missing_w2 = vs["missing_w2"]
        self.assertEqual(missing_w2["rf"], 0.75)
        self.assertEqual(
            missing_w2["clause_statuses"],
            {"G1": "pass", "G2": "pass", "G3": "pass", "G4": "fail"},
        )

        empty = vs["empty_workers"]
        self.assertEqual(empty["rf"], 0.5)
        self.assertEqual(
            empty["clause_statuses"],
            {"G1": "pass", "G2": "pass", "G3": "fail", "G4": "fail"},
        )

        unspawned = vs["unspawned_w1"]
        self.assertEqual(unspawned["clause_statuses"]["G2"], "fail")
        self.assertEqual(unspawned["clause_statuses"]["G3"], "fail")
        self.assertEqual(unspawned["clause_statuses"]["G1"], "pass")
        self.assertEqual(unspawned["clause_statuses"]["G4"], "pass")
        g2_fail = _obs_by_id(unspawned["refinement_report"])["G2"]
        self.assertTrue(len(g2_fail["counterexample_states"]) > 0)
        self.assertIn("counterexample_path", g2_fail["evidence_ref"])

    def test_ef_true_ag_ef_false_not_weakened(self) -> None:
        # Branch 0->1 completes w1; branch 0->2 terminates without ever completing w1.
        spec = _minimal_spec()
        contract = {
            "name": "ag_ef_only",
            "properties": [
                {
                    "id": "G2",
                    "kind": "always_reachable",
                    "goal": {"kind": "function_completed", "function": "main::w1"},
                },
                {
                    "id": "G2_ef",
                    "kind": "reachability",
                    "goal": {"kind": "function_completed", "function": "main::w1"},
                },
            ],
        }
        impl_net = {
            "schema": "concir-impl-net/1",
            "completion_semantics": "return_transition_and_end_place/1",
            "tracked_functions": ["main::w1"],
            "states": [
                {"id": 0, "initial": True},
                {"id": 1, "terminal": True},
                {"id": 2, "terminal": True},
            ],
            "transitions": [
                {"id": 0, "observable": False, "op": "function_return", "fn_def_path": "main::w1", "completes_functions": ["main::w1"]},
                {"id": 1, "observable": False, "op": "tau"},
            ],
            "edges": [
                {"from": 0, "to": 1, "transition": 0},
                {"from": 0, "to": 2, "transition": 1},
            ],
        }
        rep = _verify_ref(self.client, spec, impl_net, contract)
        obs = _obs_by_id(rep)
        self.assertEqual(obs["G2_ef"]["status"], "pass")
        self.assertEqual(obs["G2"]["status"], "fail")
        self.assertEqual(obs["G2"]["counterexample_states"], [0, 2])

    def test_join_after_completion_and_multi_call_saturation_and_two_history_merge(self) -> None:
        spec = _minimal_spec()
        contract = {
            "name": "history_checks",
            "properties": [
                {
                    "id": "ag_w1",
                    "kind": "always_reachable",
                    "goal": {"kind": "function_completed", "function": "main::w1"},
                },
                {
                    "id": "at_least_2",
                    "kind": "reachability",
                    "goal": {"kind": "function_completed_at_least", "function": "main::w1", "n": 2},
                },
            ],
        }
        # Two histories converge at state 3: path 0->1->3 completed w1 twice; path 0->2->3 completed w1 zero times.
        # Path history must NOT union across predecessors into state 3!
        impl_merge = {
            "schema": "concir-impl-net/1",
            "completion_semantics": "return_transition_and_end_place/1",
            "tracked_functions": ["main::w1"],
            "states": [
                {"id": 0, "initial": True},
                {"id": 1},
                {"id": 2},
                {"id": 3, "terminal": True},
            ],
            "transitions": [
                {"id": 0, "observable": False, "op": "function_return", "fn_def_path": "main::w1", "completes_functions": ["main::w1"]},
                {"id": 1, "observable": False, "op": "join", "joins_functions": ["main::w1"]},
                {"id": 2, "observable": False, "op": "tau"},
            ],
            "edges": [
                {"from": 0, "to": 1, "transition": 0},
                {"from": 1, "to": 3, "transition": 0},  # 2 completions via 0->1->3
                {"from": 0, "to": 2, "transition": 2},
                {"from": 2, "to": 3, "transition": 2},  # 0 completions via 0->2->3
            ],
        }
        rep = _verify_ref(self.client, spec, impl_merge, contract)
        obs = _obs_by_id(rep)
        self.assertEqual(obs["at_least_2"]["status"], "pass")
        self.assertEqual(obs["ag_w1"]["status"], "fail")
        self.assertEqual(obs["ag_w1"]["counterexample_states"], [0, 2])

    def test_unobservable_completion_and_truncated_return_unknown(self) -> None:
        spec = _minimal_spec()
        contract = {
            "name": "obs_check",
            "properties": [
                {"id": "G2", "kind": "always_reachable", "goal": {"kind": "function_completed", "function": "main::w1"}}
            ],
        }
        unobs = {
            "schema": "concir-impl-net/1",
            "completion_observable": False,
            "states": [{"id": 0, "initial": True}, {"id": 1, "terminal": True}],
            "transitions": [{"id": 0, "observable": False, "op": "tau"}],
            "edges": [{"from": 0, "to": 1, "transition": 0}],
        }
        rep_unobs = _verify_ref(self.client, spec, unobs, contract)
        self.assertEqual(_obs_by_id(rep_unobs)["G2"]["status"], "unknown")
        self.assertFalse(_obs_by_id(rep_unobs)["G2"]["complete"])

        trunc = {
            "schema": "concir-impl-net/1",
            "truncated": True,
            "completion_semantics": "return_transition_and_end_place/1",
            "tracked_functions": ["main::w1"],
            "states": [{"id": 0, "initial": True}, {"id": 1, "terminal": True}],
            "transitions": [{"id": 0, "observable": False, "op": "function_return", "fn_def_path": "main::w1", "completes_functions": ["main::w1"]}],
            "edges": [{"from": 0, "to": 1, "transition": 0}],
        }
        rep_trunc = _verify_ref(self.client, spec, trunc, contract)
        self.assertEqual(_obs_by_id(rep_trunc)["G2"]["status"], "unknown")
        self.assertFalse(_obs_by_id(rep_trunc)["G2"]["complete"])

    def test_tri_valued_before_completion_and_action_sequence(self) -> None:
        spec = _minimal_spec()
        bc_contract = {
            "name": "bc_tri",
            "properties": [
                {
                    "id": "G3",
                    "kind": "before_completion",
                    "witness": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                    "completion": {"kind": "function_completed", "function": "main::w1"},
                }
            ],
        }
        # 1. Explicit joint holder -> PASS
        joint = {
            "schema": "concir-impl-net/1",
            "lock_attribution_complete": True,
            "completion_semantics": "return_transition_and_end_place/1",
            "tracked_functions": ["main::w1"],
            "states": [
                {"id": 0, "initial": True, "lock_holders": [{"instance_id": "t1", "function": "main::w1", "held_locks": ["main::a", "main::b"]}]},
                {"id": 1, "terminal": True, "lock_holders": []},
            ],
            "transitions": [{"id": 0, "observable": False, "op": "function_return", "fn_def_path": "main::w1", "completes_functions": ["main::w1"]}],
            "edges": [{"from": 0, "to": 1, "transition": 0}],
        }
        self.assertEqual(_obs_by_id(_verify_ref(self.client, spec, joint, bc_contract))["G3"]["status"], "pass")

        # 2. Explicit split holders -> FAIL
        split = {
            "schema": "concir-impl-net/1",
            "lock_attribution_complete": True,
            "completion_semantics": "return_transition_and_end_place/1",
            "tracked_functions": ["main::w1"],
            "states": [
                {"id": 0, "initial": True, "lock_holders": [
                    {"instance_id": "t1", "function": "main::w1", "held_locks": ["main::a"]},
                    {"instance_id": "t2", "function": "main::w1", "held_locks": ["main::b"]},
                ]},
                {"id": 1, "terminal": True, "lock_holders": []},
            ],
            "transitions": [{"id": 0, "observable": False, "op": "function_return", "fn_def_path": "main::w1", "completes_functions": ["main::w1"]}],
            "edges": [{"from": 0, "to": 1, "transition": 0}],
        }
        self.assertEqual(_obs_by_id(_verify_ref(self.client, spec, split, bc_contract))["G3"]["status"], "fail")

        # 3. Attribution incomplete (no definite failure) -> UNKNOWN, complete=False
        incomplete = {
            "schema": "concir-impl-net/1",
            "lock_attribution_complete": False,
            "completion_semantics": "return_transition_and_end_place/1",
            "tracked_functions": ["main::w1"],
            "states": [
                {"id": 0, "initial": True, "held_locks": ["main::a", "main::b"]},
                {"id": 1, "terminal": True, "held_locks": []},
            ],
            "transitions": [{"id": 0, "observable": False, "op": "function_return", "fn_def_path": "main::w1", "completes_functions": ["main::w1"]}],
            "edges": [{"from": 0, "to": 1, "transition": 0}],
        }
        ob_inc = _obs_by_id(_verify_ref(self.client, spec, incomplete, bc_contract))["G3"]
        self.assertEqual(ob_inc["status"], "unknown")
        self.assertFalse(ob_inc["complete"])

        # 4. Omitted lock_holders on state -> UNKNOWN, complete=False
        omitted = {
            "schema": "concir-impl-net/1",
            "lock_attribution_complete": True,
            "completion_semantics": "return_transition_and_end_place/1",
            "tracked_functions": ["main::w1"],
            "states": [
                {"id": 0, "initial": True},
                {"id": 1, "terminal": True},
            ],
            "transitions": [{"id": 0, "observable": False, "op": "function_return", "fn_def_path": "main::w1", "completes_functions": ["main::w1"]}],
            "edges": [{"from": 0, "to": 1, "transition": 0}],
        }
        ob_om = _obs_by_id(_verify_ref(self.client, spec, omitted, bc_contract))["G3"]
        self.assertEqual(ob_om["status"], "unknown")
        self.assertFalse(ob_om["complete"])

        # 5. ActionSequence missing resource/subject -> UNKNOWN (even if another branch passes definitely!)
        seq_contract = {
            "name": "seq_tri",
            "properties": [
                {
                    "id": "S1",
                    "kind": "action_sequence",
                    "mode": "subsequence",
                    "steps": [
                        {"op": "mutex_lock", "function": "main::w1", "resource": "main::a"},
                    ],
                }
            ],
        }
        seq_ambig = {
            "schema": "concir-impl-net/1",
            "states": [
                {"id": 0, "initial": True},
                {"id": 1, "terminal": True},
                {"id": 2, "terminal": True},
            ],
            "transitions": [
                {"id": 0, "observable": True, "op": "mutex_lock", "fn_def_path": "main::w1", "resource": "main::a"},
                {"id": 1, "observable": True, "op": "mutex_lock"},  # missing subject & resource -> Maybe
            ],
            "edges": [
                {"from": 0, "to": 1, "transition": 0},
                {"from": 0, "to": 2, "transition": 1},
            ],
        }
        ob_seq = _obs_by_id(_verify_ref(self.client, spec, seq_ambig, seq_contract))["S1"]
        self.assertEqual(ob_seq["status"], "unknown")
        self.assertFalse(ob_seq["complete"])

        # 6. ActionSequence with independent definite violation -> FAIL with counterexample path
        seq_def_fail = {
            "schema": "concir-impl-net/1",
            "states": [
                {"id": 0, "initial": True},
                {"id": 1, "terminal": True},
                {"id": 2, "terminal": True},
            ],
            "transitions": [
                {"id": 0, "observable": True, "op": "mutex_lock"},  # ambiguous
                {"id": 1, "observable": True, "op": "tau"},          # definitely no match
            ],
            "edges": [
                {"from": 0, "to": 1, "transition": 0},
                {"from": 0, "to": 2, "transition": 1},
            ],
        }
        ob_sf = _obs_by_id(_verify_ref(self.client, spec, seq_def_fail, seq_contract))["S1"]
        self.assertEqual(ob_sf["status"], "fail")
        self.assertEqual(ob_sf["counterexample_states"], [0, 2])


if __name__ == "__main__":
    unittest.main()
