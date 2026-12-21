"""R2 P0-1 regression tests: requirement preservation, hash binding, and migration."""

from __future__ import annotations

import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from concplan.core.client import ConcirClient
from concplan.core.providers import ScriptedProvider
from concplan.workflow.build_stage import build_approved_plan
from concplan.planning import (
    IntentContract,
    PlanBundle,
    ProofSummary,
    approve_plan,
    create_plan,
    diff_intent_contracts,
    migrate_legacy_plan_bundle,
    revise_plan,
)
from tests._helpers import real_binary
from tests.test_planning_workflow import _sample_intent_json, _sample_scir, _valid_plan_md


def _baseline_intent_with_preserved() -> dict:
    s = _sample_intent_json(workers=2)
    s["contract"]["properties"][1] = {
        "id": "p_live",
        "kind": "always_reachable",
        "goal": {"kind": "function_completed", "function": "main::w1"},
        "req": ["G2"],
    }
    s["contract"]["preserved"] = [
        {
            "kind": "reachable",
            "description": "both locks held simultaneously by w1",
            "goal": {
                "kind": "holds_all",
                "function": "main::w1",
                "resources": ["main::lock_a", "main::lock_b"],
            },
            "req": ["G1"],
        }
    ]
    s["requirement_mappings"] = [
        {
            "clause_id": "G2",
            "contract_property_id": "p_live",
            "scir_targets": ["main::w1"],
        }
    ]
    s["goals"][1]["source_clauses"] = ["R1"]
    return s


class R2RequirementAndBundleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.binary = real_binary()
        if cls.binary is None:
            raise unittest.SkipTest("concir-backend binary required")

    def test_diff_catches_all_seven_probe_mutations_while_allowing_equivalent_rewrites(self) -> None:
        s = _baseline_intent_with_preserved()

        mutations = (
            ("AG_EF_to_EF", lambda v: v["contract"]["properties"][1].__setitem__("kind", "reachability"), "p_live"),
            ("change-owner", lambda v: v["contract"]["properties"][1]["goal"].__setitem__("function", "main::w2"), "p_live"),
            ("remove-preserved", lambda v: v["contract"].__setitem__("preserved", []), "both locks held"),
            ("remove-mapping", lambda v: v.__setitem__("requirement_mappings", []), "G2"),
            ("weaken-source", lambda v: v["goals"][1].__setitem__("source_clauses", []), "G2"),
            ("change-req", lambda v: v["contract"]["properties"][1].__setitem__("req", ["G1"]), "G2"),
            ("reduce-bounds", lambda v: v["contract"].__setitem__("bounds", {"max_threads": 1}), "max_threads"),
        )
        for label, mutate, expected_hint in mutations:
            v = copy.deepcopy(s)
            mutate(v)
            diff = diff_intent_contracts(s, v)
            self.assertFalse(diff.preserves_requirements, f"{label} unexpectedly preserved: {diff.as_dict()}")
            self.assertTrue(diff.requires_user_approval, f"{label} should require user approval")
            joined = " ".join(diff.reasons) + " " + json.dumps(diff.as_dict())
            self.assertIn(expected_hint, joined, f"{label} missing hint {expected_hint!r} in {diff.as_dict()}")

        # Positive invariance: dict key order, commutative holds_all resource order,
        # search-only bound changes (`max_states`), and design_choice lock-order changes must preserve.
        v_ok = copy.deepcopy(s)
        v_ok["contract"]["preserved"][0]["goal"]["resources"] = ["main::lock_b", "main::lock_a"]
        v_ok["contract"]["bounds"] = {"max_states": 5000, "max_depth": 120}
        v_ok["assumptions"] = [
            {"id": "A1", "dimension": "worker_count", "assumption": "2 concurrent transfer workers", "rationale": "Default"},
            {"id": "A2", "dimension": "lock_ordering", "assumption": "Acquire lock_b before lock_a", "kind": "design_choice", "rationale": "Total order"},
        ]
        diff_ok = diff_intent_contracts(s, v_ok)
        self.assertTrue(diff_ok.preserves_requirements, f"equivalent edit blocked: {diff_ok.as_dict()}")

        # Duplicate property IDs or dangling mapping reference must fail preservation.
        v_dup = copy.deepcopy(s)
        v_dup["contract"]["properties"].append(copy.deepcopy(v_dup["contract"]["properties"][0]))
        self.assertFalse(diff_intent_contracts(s, v_dup).preserves_requirements)

        v_dang = copy.deepcopy(s)
        v_dang["requirement_mappings"].append(
            {"clause_id": "G2", "contract_property_id": "missing_prop", "scir_targets": ["main::w1"]}
        )
        self.assertFalse(diff_intent_contracts(s, v_dang).preserves_requirements)

    def test_consecutive_two_round_backtrack_keeps_authorized_baseline_and_unattended_rejects(self) -> None:
        base_intent = _sample_intent_json(workers=2)
        base_intent["contract"]["properties"][1] = {
            "id": "p_live",
            "kind": "always_reachable",
            "goal": {"kind": "function_completed", "function": "main::w1"},
            "req": ["G2"],
        }
        weakened_1 = copy.deepcopy(base_intent)
        weakened_1["contract"]["properties"][1]["kind"] = "reachability"
        weakened_2 = copy.deepcopy(weakened_1)
        weakened_2["contract"]["properties"][1]["goal"]["function"] = "main::w2"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = ConcirClient(self.binary, workdir=root / "calls")

            b0 = create_plan(
                "Two workers transfer safely.",
                client=client,
                out_dir=root / "plan0",
                intent_provider=ScriptedProvider([{"text": json.dumps(base_intent)}]),
                scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                blueprint_provider=ScriptedProvider([{"text": _valid_plan_md()}]),
                approve=True,
            )
            self.assertTrue(b0.approved)
            self.assertIsNotNone(b0.task_identity_id)

            # Unattended revision cannot accept a weakened requirement.
            with self.assertRaises(ValueError):
                revise_plan(
                    b0,
                    "Downgrade liveness",
                    client=client,
                    out_dir=root / "rev_unattended",
                    intent_provider=ScriptedProvider([{"text": json.dumps(weakened_1)}]),
                    scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                    blueprint_provider=ScriptedProvider([{"text": _valid_plan_md()}]),
                    unattended=True,
                )

            # Interactive round 1 produces unapproved bundle with needs_plan_reapproval=True.
            r1 = revise_plan(
                b0,
                "Try weaker liveness",
                client=client,
                out_dir=root / "rev1",
                intent_provider=ScriptedProvider([{"text": json.dumps(weakened_1)}]),
                scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                blueprint_provider=ScriptedProvider([{"text": _valid_plan_md()}]),
                approve=False,
            )
            self.assertFalse(r1.approved)
            self.assertTrue(r1.needs_plan_reapproval)
            self.assertEqual(r1.task_identity_id, b0.task_identity_id)

            # Consecutive round 2 MUST still diff against authorized `b0`, NOT unapproved `r1`,
            # so `AG EF -> EF` from round 1 cannot silently disappear!
            r2 = revise_plan(
                r1,
                "Also change owner to w2",
                client=client,
                out_dir=root / "rev2",
                intent_provider=ScriptedProvider([{"text": json.dumps(weakened_2)}]),
                scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir())}]),
                blueprint_provider=ScriptedProvider([{"text": _valid_plan_md()}]),
                approve=False,
            )
            self.assertFalse(r2.approved)
            self.assertTrue(r2.needs_plan_reapproval)
            self.assertFalse((r2.requirement_diff or {}).get("preserves_requirements", True))
            self.assertEqual(r2.task_identity_id, b0.task_identity_id)

    def test_editing_plan_md_invalidates_hash_and_blocks_build_before_codegen(self) -> None:
        s = _baseline_intent_with_preserved()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            b = PlanBundle(
                title="Test",
                nl_spec="Test",
                intent=IntentContract.from_raw(s, source_nl="Test"),
                contract=s["contract"],
                scir=_sample_scir(),
                lowered_cir=_sample_scir(),
                repaired_cir=None,
                trace_map={"sids": []},
                proof_summary=ProofSummary.from_dict({"status": "PASS", "complete": True}),
                plan_md=_valid_plan_md(),
                plan_hash="",
                approved=True,
                approval_source="user_explicit",
                task_identity_id="task-r2-test",
            )
            b.plan_hash = b.compute_hash()
            b.save(root / "plan")

            # Tamper ONLY plan.md on disk.
            (root / "plan" / "plan.md").write_text("Different implementation instructions\n", encoding="utf-8")
            tampered = PlanBundle.load(root / "plan")
            self.assertNotEqual(tampered.plan_hash, tampered.compute_hash())

            client = ConcirClient(self.binary, workdir=root / "calls")
            called = {"codegen": 0}
            with mock.patch("concplan.workflow.build_stage.default_codegen", side_effect=lambda *a, **kw: called.__setitem__("codegen", 1)):
                res = build_approved_plan(
                    tampered,
                    client=client,
                    out_dir=root / "build",
                    hole_provider=ScriptedProvider([{"text": "{}"}]),
                )
            self.assertEqual(res.status, "failed", res)
            self.assertEqual(called["codegen"], 0, "codegen ran despite plan.md hash mismatch")
            self.assertIn("hash", (res.error or "").lower())

    def test_legacy_migration_invalidates_proof_and_requires_real_reverification_before_approve_and_build(self) -> None:
        s = _sample_intent_json(workers=2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            client = ConcirClient(self.binary, workdir=root / "calls")
            scir = _sample_scir()

            legacy_raw = {
                "schema": "concplan-plan-bundle/1",
                "plan_schema_version": 1,
                "title": "Legacy",
                "nl_spec": "Two workers transfer safely.",
                "approved": True,
                "intent": s,
                "contract": s["contract"],
                "scir": scir,
                "lowered_cir": {"tampered_arbitrary": True},
                "proof_summary": {"status": "PASS", "complete": True},
                "plan_md": _valid_plan_md(),
            }
            migrated = migrate_legacy_plan_bundle(legacy_raw)
            migrated.save(root / "migrated")

            self.assertFalse(migrated.approved)
            self.assertTrue(migrated.needs_reverification)
            self.assertIsNone(migrated.lowered_cir)
            self.assertNotEqual(str(migrated.proof_summary.status).upper(), "PASS")

            # Cannot bypass re-verification via approve_plan(acknowledge_requirement_change=True).
            with self.assertRaises(ValueError):
                approve_plan(migrated, acknowledge_requirement_change=True)

            # Cannot build migrated bundle before re-verification.
            res_blocked = build_approved_plan(
                migrated,
                client=client,
                out_dir=root / "build_blocked",
                hole_provider=ScriptedProvider([{"text": "{}"}]),
                require_approval=False,
            )
            self.assertEqual(res_blocked.status, "failed", res_blocked)
            self.assertIn("re-verif", (res_blocked.error or "").lower())

            # After re-verifying with real concir-backend, approve_plan succeeds cleanly.
            from concplan.planning import reverify_plan_bundle

            reverified = reverify_plan_bundle(migrated, client=client, out_dir=root / "reverify")
            self.assertFalse(reverified.needs_reverification)
            self.assertEqual(str(reverified.proof_summary.status).upper(), "PASS")
            self.assertTrue(reverified.proof_summary.complete)
            approved = approve_plan(reverified, acknowledge_requirement_change=True)
            self.assertTrue(approved.approved)


if __name__ == "__main__":
    unittest.main()
