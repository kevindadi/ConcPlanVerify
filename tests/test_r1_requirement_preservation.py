"""R1 Section 1 tests: requirement preservation, canonical hash binding, and epoch isolation."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path

from concplan.code_verify.static_verify import StaticVerificationReport
from concplan.core.concir_client import ConcirClient
from concplan.core.providers import ScriptedProvider
from concplan.pipeline.e2e import build_approved_plan
from concplan.planning import (
    AssumptionItem,
    GoalItem,
    IntentContract,
    PlanBundle,
    ProofSummary,
    approve_plan,
    compute_bundle_hash,
    create_plan,
    diff_intent_contracts,
    migrate_legacy_plan_bundle,
    render_fallback_plan_markdown,
    revise_plan,
)
from tests._helpers import real_binary
from tests.test_planning_workflow import _sample_intent_json, _sample_scir, _valid_plan_md


class R1RequirementPreservationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.client = ConcirClient(real_binary(), workdir=self.root / "work")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_diff_detects_dropped_or_weakened_goals_and_strengthening_assumptions(self) -> None:
        base_raw = _sample_intent_json(workers=2)
        base_intent = IntentContract.from_raw(base_raw, source_nl="transfer")

        # Dropping a mandatory goal fails preservation.
        dropped = copy.deepcopy(base_raw)
        dropped["goals"] = [g for g in dropped["goals"] if g["id"] != "G2"]
        d1 = diff_intent_contracts(base_intent, dropped)
        self.assertFalse(d1.preserves_requirements)
        self.assertTrue(d1.requires_user_approval)
        self.assertEqual(len(d1.dropped_goals), 1)
        self.assertEqual(d1.dropped_goals[0]["id"], "G2")

        # Downgrading mandatory=True -> False or editing description fails preservation.
        weakened = copy.deepcopy(base_raw)
        weakened["goals"][0]["mandatory"] = False
        d2 = diff_intent_contracts(base_intent, weakened)
        self.assertFalse(d2.preserves_requirements)
        self.assertTrue(d2.requires_user_approval)
        self.assertEqual(d2.weakened_goals[0]["id"], "G1")

        # Adding an environment / verification_bound assumption fails preservation.
        tightened = copy.deepcopy(base_raw)
        tightened["assumptions"].append(
            {
                "id": "A9",
                "kind": "environment",
                "dimension": "scheduler",
                "assumption": "Assume single-threaded fairness only",
            }
        )
        d3 = diff_intent_contracts(base_intent, tightened)
        self.assertFalse(d3.preserves_requirements)
        self.assertTrue(d3.requires_user_approval)
        self.assertEqual(len(d3.added_strengthening_assumptions), 1)

        # Adding a non-strengthening design_choice assumption preserves requirements.
        design_only = copy.deepcopy(base_raw)
        design_only["assumptions"].append(
            {
                "id": "A10",
                "kind": "design_choice",
                "dimension": "lock_impl",
                "assumption": "Use FIFO fairness policy in implementation helper",
            }
        )
        d4 = diff_intent_contracts(base_intent, design_only)
        self.assertTrue(d4.preserves_requirements)
        self.assertFalse(d4.requires_user_approval)
        self.assertEqual(len(d4.added_design_choice_assumptions), 1)

        # Optional (mandatory=False) goals may be dropped if desired.
        opt_base = copy.deepcopy(base_raw)
        opt_base["goals"].append(
            {"id": "G_OPT", "category": "liveness", "mandatory": False, "description": "Optional telemetry"}
        )
        d5 = diff_intent_contracts(opt_base, base_intent)
        self.assertTrue(d5.preserves_requirements)

    def test_backtrack_refuses_silent_goal_weakening_and_requires_reapproval(self) -> None:
        base_raw = _sample_intent_json(workers=2)
        weakened_raw = copy.deepcopy(base_raw)
        weakened_raw["goals"] = [g for g in weakened_raw["goals"] if g["id"] != "G2"]
        weakened_raw["contract"]["properties"] = [
            p for p in weakened_raw["contract"]["properties"] if p["id"] == "p_dl"
        ]

        # Attempt 1 of backtrack drops G2 (rejected and fed back), Attempt 2 restores G2.
        intent_prov = ScriptedProvider(
            [
                {"text": json.dumps(base_raw)},
                {"text": json.dumps(weakened_raw)},
                {"text": json.dumps(base_raw)},
            ]
        )
        scir_prov = ScriptedProvider(
            [
                {"text": json.dumps({"unrealizable": {"reason": "need subtask refactor"}})},
                {"text": json.dumps(_sample_scir(reverse_w2_locks=False))},
            ]
        )
        bundle = create_plan(
            "Transfer with safety and liveness",
            client=self.client,
            out_dir=self.root / "bt-preserve",
            intent_provider=intent_prov,
            scir_provider=scir_prov,
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md("Preserved")}]),
            max_intent_rounds=2,
            max_replan_rounds=1,
            enable_deterministic_repair=False,
            approve=True,
        )
        self.assertTrue(bundle.approved)
        self.assertFalse(bundle.needs_plan_reapproval)
        self.assertEqual({g.id for g in bundle.intent.goals}, {"G1", "G2", "G3"})

        # If backtrack never restores mandatory G2, bundle must stay unapproved with requirement_diff.
        weakened_always = create_plan(
            "Transfer dropping G2",
            client=self.client,
            out_dir=self.root / "bt-weak-stays-unapproved",
            intent_provider=ScriptedProvider([{"text": json.dumps(base_raw)}, {"text": json.dumps(weakened_raw)}]),
            scir_provider=ScriptedProvider(
                [
                    {"text": json.dumps({"unrealizable": {"reason": "cannot reach G2"}})},
                    {"text": json.dumps(_sample_scir(reverse_w2_locks=False))},
                ]
            ),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md("Weakened")}]),
            max_intent_rounds=1,
            max_replan_rounds=1,
            enable_deterministic_repair=False,
            approve=True,
        )
        self.assertFalse(weakened_always.approved)
        self.assertTrue(weakened_always.needs_plan_reapproval)
        self.assertIsNotNone(weakened_always.requirement_diff)
        self.assertFalse(weakened_always.requirement_diff["preserves_requirements"])

        build_blocked = build_approved_plan(
            weakened_always,
            client=self.client,
            out_dir=self.root / "build-blocked-reapproval",
            hole_provider=ScriptedProvider([]),
            codegen_mode="anchor",
            approve=True,
        )
        self.assertEqual(build_blocked.status, "needs_plan_reapproval")

    def test_unknown_verdict_refuses_step1_goal_weakening_backtrack(self) -> None:
        tight_raw = copy.deepcopy(_sample_intent_json(workers=2))
        tight_raw["goals"] = [
            g for g in tight_raw["goals"] if g["id"] in {"G1", "G3"}
        ]
        tight_raw["contract"] = {
            "name": "bounded_unknown",
            "properties": [{"kind": "deadlock_free", "id": "p_dl", "req": ["G1"]}],
            "bounds": {"max_states": 2},
        }
        intent_prov = ScriptedProvider([{"text": json.dumps(tight_raw)}, {"text": json.dumps(tight_raw)}])
        scir_prov = ScriptedProvider([{"text": json.dumps(_sample_scir(reverse_w2_locks=False))}])
        with self.assertRaises(RuntimeError) as ctx:
            create_plan(
                "Bounded unknown test",
                client=self.client,
                out_dir=self.root / "unknown-no-backtrack",
                intent_provider=intent_prov,
                scir_provider=scir_prov,
                blueprint_provider=ScriptedProvider([]),
                max_scir_rounds=1,
                max_replan_rounds=1,
                enable_deterministic_repair=False,
            )
        self.assertIn("refusing Step 1 requirement-weakening backtrack", str(ctx.exception))
        # Must NOT have attempted Step 1 backtrack (only 1 intent call).
        self.assertEqual(len(intent_prov.calls), 1)

    def test_deterministic_repair_preserves_scir_and_hash_binds_all_inputs(self) -> None:
        abba_dir = Path(__file__).resolve().parent / "fixtures/abba_2lock"
        buggy_scir = json.loads((abba_dir / "buggy.cir.json").read_text(encoding="utf-8"))
        abba_contract = json.loads((abba_dir / "contract.json").read_text(encoding="utf-8"))
        abba_contract["properties"][0]["req"] = ["G1"]
        for p in abba_contract.get("preserved") or []:
            p["req"] = ["G1"]
        raw = {
            "title": "ABBA Two Lock",
            "summary": "Acquire locks a and b safely.",
            "goals": [
                {"id": "G1", "category": "safety", "verifiable": True, "description": "No AB-BA deadlock"},
            ],
            "assumptions": [
                {"id": "A1", "dimension": "worker_count", "assumption": "2 threads t1 and t2"},
            ],
            "scope": {"verified_concurrency": ["Mutex a, b acquisition order"], "deferred_sequential": []},
            "entities": {
                "roles": ["t1", "t2"],
                "resources": [
                    {"name": "a", "kind": "Mutex", "domain": "unit"},
                    {"name": "b", "kind": "Mutex", "domain": "unit"},
                ],
            },
            "contract": abba_contract,
        }
        bundle = create_plan(
            "Deterministic repair binding",
            client=self.client,
            out_dir=self.root / "det-repair",
            intent_provider=ScriptedProvider([{"text": json.dumps(raw)}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(buggy_scir)}]),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md("Repaired")}]),
            enable_deterministic_repair=True,
            approve=True,
        )
        self.assertEqual(bundle.plan_schema_version, 2)
        self.assertEqual(bundle.proof_summary.repair_mode, "deterministic_repair")
        self.assertIsNotNone(bundle.repaired_cir)
        # SCIR stays distinct from CIR-level deterministic repair.
        self.assertEqual(bundle.scir, buggy_scir)
        self.assertEqual(bundle.effective_cir(), bundle.repaired_cir)

        # Mutating lowered_cir / trace_map / proof_summary / intent must fail build admission.
        for field_name, mutator in (
            ("lowered_cir", lambda d: d["lowered_cir"].__setitem__("version", "9.9.9")),
            ("repaired_cir", lambda d: d["repaired_cir"].__setitem__("version", "9.9.9")),
            ("intent", lambda d: d["intent"]["goals"][0].__setitem__("description", "Tampered")),
            ("proof_summary", lambda d: d["proof_summary"].__setitem__("states_explored", 999999)),
        ):
            tampered_dir = self.root / f"tampered-{field_name}"
            tampered_dir.mkdir(parents=True, exist_ok=True)
            bundle.save(tampered_dir)
            bundle_path = tampered_dir / "plan_bundle.json"
            data = json.loads(bundle_path.read_text(encoding="utf-8"))
            mutator(data)
            bundle_path.write_text(json.dumps(data), encoding="utf-8")
            res = build_approved_plan(
                tampered_dir,
                client=self.client,
                out_dir=self.root / f"build-tampered-{field_name}",
                hole_provider=ScriptedProvider([]),
            )
            self.assertEqual(res.status, "failed", f"expected tamper rejection for {field_name}")
            self.assertIn("hash mismatch", (res.error or "").lower())

    def test_load_does_not_autofill_missing_hash_or_lowered_cir_and_rejects_v1(self) -> None:
        raw = _sample_intent_json(workers=2)
        scir = _sample_scir(reverse_w2_locks=False)
        bundle = create_plan(
            "Load strictness test",
            client=self.client,
            out_dir=self.root / "strict-load",
            intent_provider=ScriptedProvider([{"text": json.dumps(raw)}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(scir)}]),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md("Strict")}]),
            approve=True,
        )

        # Missing plan_hash & missing lowered_cir must NOT be auto-reconstructed by load().
        stripped_dir = self.root / "stripped-bundle"
        stripped_dir.mkdir(parents=True, exist_ok=True)
        bundle.save(stripped_dir)
        data = json.loads((stripped_dir / "plan_bundle.json").read_text(encoding="utf-8"))
        data.pop("plan_hash", None)
        data["lowered_cir"] = None
        (stripped_dir / "plan_bundle.json").write_text(json.dumps(data), encoding="utf-8")
        reloaded = PlanBundle.load(stripped_dir)
        self.assertEqual(reloaded.plan_hash, "")
        self.assertIsNone(reloaded.lowered_cir)
        with self.assertRaises(ValueError):
            approve_plan(reloaded)

        # Schema v1 must be rejected until explicitly migrated.
        v1_dir = self.root / "legacy-v1"
        v1_dir.mkdir(parents=True, exist_ok=True)
        bundle.save(v1_dir)
        v1_data = json.loads((v1_dir / "plan_bundle.json").read_text(encoding="utf-8"))
        v1_data["schema"] = "concplan-plan-bundle/1"
        v1_data["plan_schema_version"] = 1
        (v1_dir / "plan_bundle.json").write_text(json.dumps(v1_data), encoding="utf-8")
        res_v1 = build_approved_plan(
            v1_dir,
            client=self.client,
            out_dir=self.root / "build-v1",
            hole_provider=ScriptedProvider([]),
        )
        self.assertEqual(res_v1.status, "failed")
        self.assertIn("schema v1", (res_v1.error or "").lower())

        migrated = migrate_legacy_plan_bundle(v1_dir)
        self.assertEqual(migrated.plan_schema_version, 2)
        self.assertFalse(migrated.approved)
        self.assertTrue(migrated.needs_plan_reapproval)

    def test_revise_and_epoch_evidence_isolation(self) -> None:
        raw = _sample_intent_json(workers=2)
        weak = copy.deepcopy(raw)
        weak["goals"][0]["description"] = "Weakened safety promise"
        bundle = create_plan(
            "Base plan",
            client=self.client,
            out_dir=self.root / "epoch-base",
            intent_provider=ScriptedProvider([{"text": json.dumps(raw)}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir(reverse_w2_locks=False))}]),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md("Base")}]),
            approve=True,
        )

        class EpochVerifier:
            def __init__(self) -> None:
                self.calls = 0

            def verify(self, **_kwargs) -> StaticVerificationReport:
                self.calls += 1
                if self.calls == 1:
                    return StaticVerificationReport(status="fail_refinement", plugin="fake")
                return StaticVerificationReport(status="pass", plugin="fake")

        # auto_escalate_replan halts if revision changes goals (never auto-approves).
        esc_res = build_approved_plan(
            bundle,
            client=self.client,
            out_dir=self.root / "auto-esc-weak",
            hole_provider=ScriptedProvider([{"text": '{"escalate":{"reason":"cannot refine"}}'}]),
            static_verifier=EpochVerifier(),
            auto_escalate_replan=True,
            max_escalations=1,
            intent_provider=ScriptedProvider([{"text": json.dumps(weak)}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir(reverse_w2_locks=False))}]),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md("Weak")}]),
            codegen_mode="anchor",
        )
        self.assertEqual(esc_res.status, "needs_plan_reapproval")
        self.assertEqual(len(esc_res.epoch_records), 1)
        self.assertEqual(esc_res.epoch_records[0]["status"], "escalate")

        # Epoch isolation: Epoch 0 passes static check on non-hole escalation? Use direct escalation in Epoch 0,
        # then Epoch 1 fails before passing -> static_report must NOT retain a stale PASS report.
        esc_fail = build_approved_plan(
            bundle,
            client=self.client,
            out_dir=self.root / "epoch-iso",
            hole_provider=ScriptedProvider([{"text": '{"escalate":{"reason":"retry epoch 1"}}'}]),
            static_verifier=EpochVerifier(),
            auto_escalate_replan=True,
            max_escalations=1,
            intent_provider=ScriptedProvider([{"text": json.dumps(raw)}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir(reverse_w2_locks=False))}]),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md("SameGoals")}]),
            codegen_mode="anchor",
        )
        # Epoch 1 runs, calls hole_provider which is empty -> hole provider error -> failed, static_report cleared!
        self.assertEqual(esc_fail.status, "failed")
        self.assertIsNone(esc_fail.static_report)
        self.assertEqual(len(esc_fail.epoch_records), 2)
        self.assertEqual(esc_fail.epoch_records[0]["status"], "escalate")
        self.assertEqual(esc_fail.epoch_records[1]["status"], "failed")

        # Also check fallback markdown labels pre-codegen explicitly.
        md = render_fallback_plan_markdown(
            nl_spec="demo",
            intent=bundle.intent,
            scir=bundle.scir,
            proof=ProofSummary(status="UNKNOWN", complete=False),
        )
        self.assertIn("Model-Unverified (`UNKNOWN`; pre-codegen)", md)


if __name__ == "__main__":
    unittest.main()
