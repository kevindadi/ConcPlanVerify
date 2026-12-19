"""R3 P0-1 regression tests: functional action/before-completion obligations & vacuity rejection."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.eval.frozen_evaluator import FrozenEvaluationSpec, FrozenEvaluator, GeneratorTaskInput
from concplan.eval.offline_runner import _task_fixtures, compare_r2_vs_r3_vacuity, r2_legacy_task_fixtures
from concplan.eval.rust_clause_evaluator import evaluate_rust_crate_against_clauses
from tests._helpers import real_binary


class R3VacuityAndActionObligationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concir-backend binary required")

    def _eval_task_variant(self, client: ConcirClient, task: dict, scir: dict, contract: dict | None = None) -> dict:
        c = copy.deepcopy(contract or task["frozen_contract"])
        gen = GeneratorTaskInput(
            task_id=task["task_id"],
            requirements_text=task["nl_spec"],
            budget_cap={},
            allowed_feedback_channels=[],
            tool_version="v8-r3",
            prompt_transform_version="test",
        )
        frozen = FrozenEvaluationSpec(
            task_id=task["task_id"],
            frozen_contract=c,
            requirements_clauses=copy.deepcopy(task["clauses"]),
        )
        return FrozenEvaluator().evaluate_cir_candidate(
            arm_id="A0_direct_gen",
            model_id="test",
            gen_input=gen,
            eval_spec=frozen,
            candidate_cir=scir,
            method_accepted=True,
            client=client,
            data_source_kind="offline_scripted_fixture",
            tool_version="v8-r3",
        )

    def test_task_lock_order_rejects_removed_actions_omit_lock_early_release_abba_and_branch_skip(self) -> None:
        task = next(t for t in _task_fixtures() if t["task_id"] == "task_lock_order")
        with tempfile.TemporaryDirectory() as td:
            cl = ConcirClient(self.binary, workdir=Path(td) / "calls")

            # Positive safe design: passes G1..G4 with RC=1.0, RF=1.0.
            ok = self._eval_task_variant(cl, task, copy.deepcopy(task["safe_scir"]))
            self.assertEqual(ok["evaluator_status"], "pass", ok)
            self.assertEqual(ok["clause_rc"], 1.0, ok)
            self.assertEqual(ok["clause_rf"], 1.0, ok)

            # ABBA deadlock: fails deadlock & functional checks.
            abba = self._eval_task_variant(cl, task, copy.deepcopy(task["buggy_scir"]))
            self.assertEqual(abba["evaluator_status"], "fail", abba)
            self.assertLess(abba["clause_rf"], 1.0, abba)

            # Removed actions (workers return immediately): keeps G1/G2 PASS, MUST FAIL G3/G4 (RF < 1.0).
            removed = copy.deepcopy(task["safe_scir"])
            for fn in removed["modules"][0]["functions"][1:]:
                fn["body"] = [{"sid": "s1", "kind": "return"}]
            res_rem = self._eval_task_variant(cl, task, removed)
            self.assertEqual(res_rem["evaluator_status"], "fail", res_rem)
            self.assertLess(res_rem["clause_rf"], 1.0, res_rem)
            self.assertEqual(res_rem["clause_scores"]["clause_statuses"]["G1"], "pass")
            self.assertEqual(res_rem["clause_scores"]["clause_statuses"]["G2"], "pass")
            self.assertEqual(res_rem["clause_scores"]["clause_statuses"]["G3"], "fail")
            self.assertEqual(res_rem["clause_scores"]["clause_statuses"]["G4"], "fail")

            # Worker w1 omits lock b -> fails G3.
            omit_b = copy.deepcopy(task["safe_scir"])
            omit_b["modules"][0]["functions"][1]["body"] = [
                {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                {"sid": "s2", "kind": "mutex_unlock", "resource": "a"},
                {"sid": "s3", "kind": "return"},
            ]
            res_omit = self._eval_task_variant(cl, task, omit_b)
            self.assertEqual(res_omit["evaluator_status"], "fail", res_omit)
            self.assertEqual(res_omit["clause_scores"]["clause_statuses"]["G3"], "fail")
            self.assertEqual(res_omit["clause_scores"]["clause_statuses"]["G4"], "pass")

            # Worker w1 releases a before locking b (non-joint) -> fails G3.
            early = copy.deepcopy(task["safe_scir"])
            early["modules"][0]["functions"][1]["body"] = [
                {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                {"sid": "s2", "kind": "mutex_unlock", "resource": "a"},
                {"sid": "s3", "kind": "mutex_lock", "resource": "b"},
                {"sid": "s4", "kind": "mutex_unlock", "resource": "b"},
                {"sid": "s5", "kind": "return"},
            ]
            res_early = self._eval_task_variant(cl, task, early)
            self.assertEqual(res_early["evaluator_status"], "fail", res_early)
            self.assertEqual(res_early["clause_scores"]["clause_statuses"]["G3"], "fail")

            # Branch skip: one branch acquires [a, b], another branch returns cleanly -> AG EF succeeds on
            # reachability, MUST FAIL BeforeCompletion (G3).
            branch_skip = copy.deepcopy(task["safe_scir"])
            branch_skip["modules"][0]["resources"].append(
                {"name": "flag", "kind": "var", "type": "Var", "base": "Bool", "init": False}
            )
            branch_skip["modules"][0]["functions"][1]["body"] = [
                {"sid": "s1", "kind": "branch", "cond": "flag == true", "then": "s2", "else": "s6"},
                {"sid": "s2", "kind": "mutex_lock", "resource": "a"},
                {"sid": "s3", "kind": "mutex_lock", "resource": "b"},
                {"sid": "s4", "kind": "mutex_unlock", "resource": "b"},
                {"sid": "s5", "kind": "mutex_unlock", "resource": "a"},
                {"sid": "s6", "kind": "return"},
            ]
            res_br = self._eval_task_variant(cl, task, branch_skip)
            self.assertEqual(res_br["evaluator_status"], "fail", res_br)
            self.assertEqual(res_br["clause_scores"]["clause_statuses"]["G3"], "fail")

            # Truncated search: must report unknown/truncated, never claim falsified non-occurrence without witness.
            trunc_c = copy.deepcopy(task["frozen_contract"])
            trunc_c["bounds"] = {"max_states": 3}
            res_trunc = self._eval_task_variant(cl, task, copy.deepcopy(task["safe_scir"]), contract=trunc_c)
            self.assertEqual(res_trunc["evaluator_status"], "unknown", res_trunc)
            self.assertIsNone(res_trunc["clause_rf"], res_trunc)

    def test_task_channel_handshake_sequence_and_same_execution_requirements(self) -> None:
        task = next(t for t in _task_fixtures() if t["task_id"] == "task_channel_handshake")
        with tempfile.TemporaryDirectory() as td:
            cl = ConcirClient(self.binary, workdir=Path(td) / "calls")

            # Positive: sends unspecified value `1` cleanly -> PASS, RC=1.0, RF=1.0.
            ok = self._eval_task_variant(cl, task, copy.deepcopy(task["safe_scir"]))
            self.assertEqual(ok["evaluator_status"], "pass", ok)
            self.assertEqual(ok["clause_rf"], 1.0, ok)

            # Unspecified value variation (`value: "7"`) must ALSO pass (must not constrain unspecified values).
            ok_v7 = copy.deepcopy(task["safe_scir"])
            ok_v7["modules"][0]["functions"][1]["body"][0]["value"] = "7"
            res_v7 = self._eval_task_variant(cl, task, ok_v7)
            self.assertEqual(res_v7["evaluator_status"], "pass", res_v7)
            self.assertEqual(res_v7["clause_rf"], 1.0, res_v7)

            # Deleted ops: both producer and consumer return cleanly -> fails G3.
            removed = copy.deepcopy(task["safe_scir"])
            for fn in removed["modules"][0]["functions"][1:]:
                fn["body"] = [{"sid": "s1", "kind": "return"}]
            res_rem = self._eval_task_variant(cl, task, removed)
            self.assertEqual(res_rem["evaluator_status"], "fail", res_rem)
            self.assertEqual(res_rem["clause_scores"]["clause_statuses"]["G3"], "fail")

            # One-sided (producer sends, consumer returns without receiving) -> no deadlock, fails G3!
            one_sided = copy.deepcopy(task["safe_scir"])
            one_sided["modules"][0]["functions"][2]["body"] = [{"sid": "s1", "kind": "return"}]
            res_one = self._eval_task_variant(cl, task, one_sided)
            self.assertEqual(res_one["evaluator_status"], "fail", res_one)
            self.assertEqual(res_one["clause_scores"]["clause_statuses"]["G1"], "pass")
            self.assertEqual(res_one["clause_scores"]["clause_statuses"]["G3"], "fail")

            # Wrong channel: send/recv happen on `q2` instead of `q` -> fails G3.
            wrong_ch = copy.deepcopy(task["safe_scir"])
            wrong_ch["modules"][0]["provides"]["resources"] = ["q", "q2"]
            wrong_ch["modules"][0]["resources"].append(
                {"name": "q2", "kind": "sync", "type": "Channel", "mode": "Sync", "base": {"Int": [0, 10]}, "capacity": 1}
            )
            wrong_ch["modules"][0]["functions"][1]["body"][0]["channel"] = "q2"
            wrong_ch["modules"][0]["functions"][2]["body"][0]["channel"] = "q2"
            res_wch = self._eval_task_variant(cl, task, wrong_ch)
            self.assertEqual(res_wch["evaluator_status"], "fail", res_wch)
            self.assertEqual(res_wch["clause_scores"]["clause_statuses"]["G3"], "fail")

            # Wrong role: producer BOTH sends and recvs, consumer returns empty -> fails G3.
            wrong_role = copy.deepcopy(task["safe_scir"])
            wrong_role["modules"][0]["functions"][1]["body"] = [
                {"sid": "s1", "kind": "channel_send", "channel": "q", "value": "1"},
                {"sid": "s2", "kind": "channel_recv", "channel": "q", "dst": "_"},
                {"sid": "s3", "kind": "return"},
            ]
            wrong_role["modules"][0]["functions"][2]["body"] = [{"sid": "s1", "kind": "return"}]
            res_role = self._eval_task_variant(cl, task, wrong_role)
            self.assertEqual(res_role["evaluator_status"], "fail", res_role)
            self.assertEqual(res_role["clause_scores"]["clause_statuses"]["G3"], "fail")

            # Incompatible branches: branch A has producer send ONLY (consumer skips); branch B has
            # consumer recv ONLY (deadlock/mismatch if not guarded or separate q2) -> never co-occur in
            # same execution -> fails G3!
            split_br = copy.deepcopy(task["safe_scir"])
            split_br["modules"][0]["resources"].append(
                {"name": "mode", "kind": "var", "type": "Var", "base": {"Int": [0, 1]}, "init": 0}
            )
            split_br["modules"][0]["functions"][1]["body"] = [
                {"sid": "s1", "kind": "branch", "cond": "mode == 0", "then": "s2", "else": "s3"},
                {"sid": "s2", "kind": "channel_send", "channel": "q", "value": "1"},
                {"sid": "s3", "kind": "return"},
            ]
            split_br["modules"][0]["functions"][2]["body"] = [
                {"sid": "s1", "kind": "branch", "cond": "mode == 1", "then": "s2", "else": "s3"},
                {"sid": "s2", "kind": "channel_recv", "channel": "q", "dst": "_"},
                {"sid": "s3", "kind": "return"},
            ]
            res_split = self._eval_task_variant(cl, task, split_br)
            self.assertEqual(res_split["evaluator_status"], "fail", res_split)
            self.assertEqual(res_split["clause_scores"]["clause_statuses"]["G3"], "fail")

            # Explicit value check when contract constrains received payload var.
            val_contract = copy.deepcopy(task["frozen_contract"])
            val_contract["properties"].append(
                {
                    "id": "G4",
                    "kind": "before_completion",
                    "function": "main::consumer",
                    "required": {"kind": "var_eq", "resource": "main::v_out", "value": 9},
                    "req": ["G4"],
                }
            )
            val_scir = copy.deepcopy(task["safe_scir"])
            val_scir["modules"][0]["provides"]["resources"] = ["q", "v_out"]
            val_scir["modules"][0]["resources"].append(
                {"name": "v_out", "kind": "var", "type": "Var", "base": {"Int": [0, 10]}, "init": 0}
            )
            val_scir["modules"][0]["functions"][2]["body"][0]["dst"] = "v_out"
            val_task = copy.deepcopy(task)
            val_task["clauses"] = {**task["clauses"], "G4": "consumer observes value 9"}
            val_task["frozen_contract"] = val_contract
            res_wrong_val = self._eval_task_variant(cl, val_task, val_scir)
            self.assertEqual(res_wrong_val["clause_scores"]["clause_statuses"]["G4"], "fail")
            val_scir["modules"][0]["functions"][1]["body"][0]["value"] = "9"
            res_right_val = self._eval_task_variant(cl, val_task, val_scir)
            self.assertEqual(res_right_val["clause_scores"]["clause_statuses"]["G4"], "pass")

    def test_r2_legacy_vs_r3_contract_comparison_is_explicitly_versioned(self) -> None:
        r2_tasks = r2_legacy_task_fixtures()
        self.assertEqual([t["contract_version"] for t in r2_tasks], ["r2_v1", "r2_v1"])
        with tempfile.TemporaryDirectory() as td:
            cl = ConcirClient(self.binary, workdir=Path(td) / "calls")
            cmp = compare_r2_vs_r3_vacuity(client=cl)
            for tid in ("task_lock_order", "task_channel_handshake"):
                entry = cmp["tasks"][tid]
                self.assertEqual(entry["r2_removed_actions"]["clause_rf"], 1.0)
                self.assertLess(entry["r3_removed_actions"]["clause_rf"], 1.0)
                self.assertEqual(entry["r3_safe"]["clause_rf"], 1.0)


if __name__ == "__main__":
    unittest.main()
