"""R1 Section 2 tests: bounded verification soundness, conservative POR & temporal distinctions."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.model_verify.normalize import normalize
from concplan.model_verify.runner import verify_model_candidate
from concplan.model_verify.triage import triage_verification_failure
from tests._helpers import REPO, real_binary


def _run_explore(binary: Path, prog_path: Path, contract: dict, *, no_por: bool = False, engine: str = "petri") -> dict:
    with tempfile.TemporaryDirectory() as td:
        cpath = Path(td) / "contract.json"
        cpath.write_text(json.dumps(contract), encoding="utf-8")
        argv = (
            [str(binary), "explore", str(prog_path), str(cpath)]
            if binary.stem.lower().startswith("concverify")
            else [str(binary), "explore", str(prog_path), str(cpath), engine]
        )
        if no_por:
            argv.append("--no-por")
        proc = subprocess.run(argv, capture_output=True, text=True, check=False)
        raw = json.loads(proc.stdout)
        data = dict(raw["protocol"]) if isinstance(raw.get("protocol"), dict) else dict(raw)
        data["_returncode"] = proc.returncode
        return data


class R1BoundedVerificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concir-backend binary not found")
        cls.fixtures = REPO / "tests/fixtures/r1_temporal"

    def test_truncated_ag_ef_ctl_ltl_and_health_return_unknown_never_pass_or_false_fail(self) -> None:
        prog = self.fixtures / "small_temporal_graphs/two_step_branch_cycle.json"
        contracts = [
            (
                "ag_ef",
                {
                    "name": "trunc_ag_ef",
                    "properties": [
                        {"id": "p", "kind": "always_reachable", "goal": {"kind": "var_eq", "resource": "main::done", "value": True}}
                    ],
                    "bounds": {"max_states": 3},
                },
                "branching_time_ctl_or_ag_ef_property",
            ),
            (
                "ctl_af",
                {
                    "name": "trunc_ctl_af",
                    "properties": [
                        {
                            "id": "p",
                            "kind": "ctl",
                            "formula": {"op": "af", "arg": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::done", "value": True}}},
                        }
                    ],
                    "bounds": {"max_states": 3},
                },
                "branching_time_ctl_or_ag_ef_property",
            ),
            (
                "ltl_next",
                {
                    "name": "trunc_ltl_next",
                    "properties": [
                        {
                            "id": "p",
                            "kind": "ltl",
                            "formula": {"op": "next", "arg": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::done", "value": True}}},
                        }
                    ],
                    "bounds": {"max_states": 3},
                },
                "next_step_operator_present",
            ),
            (
                "health_starve",
                {
                    "name": "trunc_health_starve",
                    "properties": [
                        {"id": "p", "kind": "health", "checks": ["deadlock", "acquire_starvation"]}
                    ],
                    "bounds": {"max_states": 3},
                },
                "health_branching_or_fair_obligation",
            ),
        ]
        for label, contract, expected_reason in contracts:
            for engine in ("petri", "interp"):
                rep = _run_explore(self.binary, prog, contract, engine=engine)
                self.assertEqual(rep["outcome"], "UNKNOWN", f"{label} ({engine}): {rep}")
                self.assertEqual(rep["_returncode"], 3, f"{label} ({engine}) exit code")
                self.assertFalse(rep["complete"])
                self.assertTrue(rep["truncated"])
                self.assertGreater(rep["frontier_state_count"], 0)
                self.assertFalse(rep["por_effective"])
                self.assertEqual(rep.get("por_disabled_reason"), expected_reason, f"{label}: {rep}")

    def test_temporal_semantic_distinctions_ef_ag_eg_af_and_x(self) -> None:
        prog = self.fixtures / "small_temporal_graphs/two_step_branch_cycle.json"
        # After join, `flag` can be 1 (checker before setter) or 0 (setter before checker).
        # At terminal states: `flag == 1` holds on some terminal paths (EF true, AG false, EG false, AF false).
        c_ef = {
            "name": "ef_true_ag_false",
            "properties": [
                {"id": "ef_flag1", "kind": "ctl", "formula": {"op": "ef", "arg": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::flag", "value": 1}}}},
                {"id": "ag_flag1", "kind": "ctl", "formula": {"op": "ag", "arg": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::flag", "value": 1}}}},
            ],
        }
        rep = _run_explore(self.binary, prog, c_ef, engine="petri")
        self.assertEqual(rep["outcome"], "FAIL")
        by_id = {p["id"]: p["outcome"] for p in rep["properties"]}
        self.assertEqual(by_id["ef_flag1"], "PASS")
        self.assertEqual(by_id["ag_flag1"], "FAIL")

        # `EG(done == false)` fails if `setter` eventually forces `done == true`? No, if `setter` sets `done=true`
        # before `main` finishes, on EVERY complete execution path `done` eventually becomes `true`:
        # `AF(done == true)` is PASS, while `AG(done == true)` is FAIL (init has `done == false`)!
        c_af_ag = {
            "name": "af_vs_ag_vs_eg",
            "properties": [
                {"id": "af_done", "kind": "ctl", "formula": {"op": "af", "arg": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::done", "value": True}}}},
                {"id": "ag_done", "kind": "ctl", "formula": {"op": "ag", "arg": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::done", "value": True}}}},
                {"id": "eg_not_done", "kind": "ctl", "formula": {"op": "eg", "arg": {"op": "not", "arg": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::done", "value": True}}}}},
            ],
        }
        rep2 = _run_explore(self.binary, prog, c_af_ag, engine="petri")
        by_id2 = {p["id"]: p["outcome"] for p in rep2["properties"]}
        self.assertEqual(by_id2["af_done"], "PASS")
        self.assertEqual(by_id2["ag_done"], "FAIL")
        self.assertEqual(by_id2["eg_not_done"], "FAIL")

        # Differential check: Interpreter == Petri and POR on == POR off on safety+reachability.
        c_safe = {
            "name": "safe_diff",
            "properties": [
                {"id": "dl", "kind": "deadlock_free"},
                {"id": "reach", "kind": "reachability", "goal": {"kind": "var_eq", "resource": "main::done", "value": True}},
            ],
        }
        r_ip = _run_explore(self.binary, prog, c_safe, no_por=False, engine="interp")
        r_in = _run_explore(self.binary, prog, c_safe, no_por=True, engine="interp")
        r_pp = _run_explore(self.binary, prog, c_safe, no_por=False, engine="petri")
        r_pn = _run_explore(self.binary, prog, c_safe, no_por=True, engine="petri")
        self.assertEqual(r_ip["outcome"], "PASS")
        self.assertEqual(r_ip["outcome"], r_in["outcome"])
        self.assertEqual(r_pp["outcome"], r_pn["outcome"])
        self.assertEqual(r_ip["outcome"], r_pp["outcome"])

    def test_partial_deadlock_bystander_buggy_vs_fixed_and_unknown_triage(self) -> None:
        bystander_dir = self.fixtures / "partial_deadlock_bystander"
        contract = json.loads((bystander_dir / "contract.json").read_text(encoding="utf-8"))
        # Strip `preserved` only for direct explore/interpret comparison or keep full contract:
        rep_buggy = _run_explore(self.binary, bystander_dir / "buggy.cir.json", contract, engine="petri")
        rep_early = _run_explore(self.binary, bystander_dir / "early_release.cir.json", contract, engine="petri")
        rep_fixed = _run_explore(self.binary, bystander_dir / "fixed.cir.json", contract, engine="petri")
        self.assertEqual(rep_buggy["outcome"], "FAIL", rep_buggy)
        self.assertEqual(rep_early["outcome"], "FAIL", rep_early)
        early_by_id = {p["id"]: p["outcome"] for p in rep_early["properties"]}
        self.assertEqual(early_by_id["no-deadlock"], "PASS", rep_early)
        self.assertEqual(early_by_id["a-completes"], "PASS", rep_early)
        self.assertEqual(early_by_id["b-completes"], "PASS", rep_early)
        self.assertEqual(early_by_id["preserved: main::a holds [main::a, main::b] at once"], "FAIL", rep_early)
        self.assertEqual(early_by_id["preserved: main::b holds [main::a, main::b] at once"], "FAIL", rep_early)
        self.assertEqual(rep_fixed["outcome"], "PASS", rep_fixed)

        # Compare holds_all preservation explicitly across early_release (FAIL) vs fixed (PASS).
        holds_contract = {
            "name": "partial-bystander-holds-all",
            "properties": [
                {
                    "id": "joint_a",
                    "kind": "reachability",
                    "goal": {"kind": "holds_all", "function": "main::a", "resources": ["main::a", "main::b"]},
                },
                {
                    "id": "joint_b",
                    "kind": "reachability",
                    "goal": {"kind": "holds_all", "function": "main::b", "resources": ["main::a", "main::b"]},
                },
            ],
        }
        holds_early = _run_explore(self.binary, bystander_dir / "early_release.cir.json", holds_contract, engine="petri")
        holds_fixed = _run_explore(self.binary, bystander_dir / "fixed.cir.json", holds_contract, engine="petri")
        self.assertEqual(holds_early["outcome"], "FAIL", holds_early)
        self.assertEqual(holds_fixed["outcome"], "PASS", holds_fixed)

    def test_ag_ef_true_while_af_false_and_separate_vs_simultaneous_goals(self) -> None:
        # 1. `AG EF (done == true)` is PASS while `AF (done == true)` is FAIL due to an unfair spin loop.
        loop_prog = self.fixtures / "small_temporal_graphs/loop_escape_ag_ef_vs_af.json"
        c_loop = {
            "name": "ag_ef_vs_af",
            "properties": [
                {
                    "id": "ag_ef_done",
                    "kind": "always_reachable",
                    "goal": {"kind": "var_eq", "resource": "main::done", "value": True},
                },
                {
                    "id": "af_done",
                    "kind": "ctl",
                    "formula": {
                        "op": "af",
                        "arg": {"op": "atom", "atom": {"kind": "var_eq", "resource": "main::done", "value": True}},
                    },
                },
            ],
        }
        rep = _run_explore(self.binary, loop_prog, c_loop, engine="petri")
        by_id = {p["id"]: p["outcome"] for p in rep["properties"]}
        self.assertEqual(by_id["ag_ef_done"], "PASS", rep)
        self.assertEqual(by_id["af_done"], "FAIL", rep)

        # 2. Mutually exclusive branches on `two_step_branch_cycle.json`:
        #    `EF (flag == 0)` PASS and `EF (flag == 1)` PASS, while `EF (flag == 0 && flag == 1)` FAIL
        #    and `AG EF (flag == 1)` FAIL once `checker` can overwrite `flag = 0` last.
        two_step = self.fixtures / "small_temporal_graphs/two_step_branch_cycle.json"
        c_sep = {
            "name": "separate_vs_simultaneous",
            "properties": [
                {"id": "ef_f0", "kind": "reachability", "goal": {"kind": "var_eq", "resource": "main::flag", "value": 0}},
                {"id": "ef_f1", "kind": "reachability", "goal": {"kind": "var_eq", "resource": "main::flag", "value": 1}},
                {
                    "id": "ef_both",
                    "kind": "reachability",
                    "goal": {
                        "kind": "and",
                        "predicates": [
                            {"kind": "var_eq", "resource": "main::flag", "value": 0},
                            {"kind": "var_eq", "resource": "main::flag", "value": 1},
                        ],
                    },
                },
                {"id": "ag_ef_f1", "kind": "always_reachable", "goal": {"kind": "var_eq", "resource": "main::flag", "value": 1}},
            ],
        }
        rep_sep = _run_explore(self.binary, two_step, c_sep, engine="petri")
        by_sep = {p["id"]: p["outcome"] for p in rep_sep["properties"]}
        self.assertEqual(by_sep["ef_f0"], "PASS", rep_sep)
        self.assertEqual(by_sep["ef_f1"], "PASS", rep_sep)
        self.assertEqual(by_sep["ef_both"], "FAIL", rep_sep)
        self.assertEqual(by_sep["ag_ef_f1"], "FAIL", rep_sep)

        # Verify Python triage classifies bounded truncation UNKNOWN distinctly from FAIL.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            client = ConcirClient(self.binary, workdir=root / "w")
            prog_dict = json.loads((self.fixtures / "small_temporal_graphs/two_step_branch_cycle.json").read_text(encoding="utf-8"))
            norm_p, _, _ = normalize(prog_dict)
            pp = root / "p.json"
            pp.write_text(json.dumps(norm_p), encoding="utf-8")
            cp = root / "c.json"
            cp.write_text(json.dumps({
                "name": "triage_unk",
                "properties": [{"id": "ag_ef_goal", "kind": "always_reachable", "goal": {"kind": "var_eq", "resource": "main::done", "value": True}}],
                "bounds": {"max_states": 3},
            }), encoding="utf-8")
            ver = verify_model_candidate(client=client, program_dict=norm_p, program_path=pp, contract_path=cp, attempt_dir=root / "att")
            self.assertEqual(ver.decision, "unknown")
            triage = triage_verification_failure(ver)
            self.assertEqual(triage.triage_category, "bounded_truncation_unknown")
            self.assertFalse(triage.can_deterministic_repair)


if __name__ == "__main__":
    unittest.main()
