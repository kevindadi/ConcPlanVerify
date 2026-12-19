"""Offline tests for v7 NL-Only Verified Plan Mode (create_plan, revise_plan, build_approved_plan)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.code_verify.static_verify import AstHolePurityPlugin, CompositeStaticVerifier
from concplan.core.concir_client import ConcirClient
from concplan.core.providers import ScriptedProvider
from concplan.formalize import (
    ensure_implication_non_vacuous,
    explain_contract_data,
    validate_contract_sanity,
)
from concplan.pipeline.e2e import build_approved_plan, run_e2e_pipeline
from concplan.planning import (
    IntentContract,
    PlanBundle,
    approve_plan,
    create_plan,
    revise_plan,
    validate_plan_markdown,
)
from tests._helpers import real_binary


def _sample_intent_json(*, workers: int = 2) -> dict:
    return {
        "title": f"Concurrent Transfer ({workers} workers)",
        "summary": "Atomic cross-account transfers under strict lock ordering.",
        "goals": [
            {"id": "G1", "category": "safety", "verifiable": True, "description": "No deadlocks across locks"},
            {"id": "G2", "category": "liveness", "verifiable": True, "description": "Workers eventually complete"},
            {"id": "G3", "category": "sequential_scope", "verifiable": False, "description": "Pure transfer math inside holes"},
        ],
        "assumptions": [
            {"id": "A1", "dimension": "worker_count", "assumption": f"{workers} concurrent transfer workers", "rationale": "Default bounded concurrency"},
            {"id": "A2", "dimension": "lock_ordering", "assumption": "Acquire lock_a before lock_b", "rationale": "Prevent AB-BA deadlock"},
        ],
        "scope": {
            "verified_concurrency": ["Mutex acquisition order and bounded balance transitions"],
            "deferred_sequential": [{"name": "h_w1", "kind": "seq_hole", "description": "Sequential pure step"}],
        },
        "entities": {
            "roles": ["w1", "w2"],
            "resources": [
                {"name": "lock_a", "kind": "Mutex", "domain": "unit"},
                {"name": "lock_b", "kind": "Mutex", "domain": "unit"},
                {"name": "total", "kind": "Var", "domain": "Int[0..=10]", "init": 2},
            ],
        },
        "contract": {
            "name": "transfer_contract",
            "properties": [
                {"kind": "deadlock_free", "id": "p_dl", "req": ["G1"]},
                {
                    "kind": "ctl",
                    "id": "p_live",
                    "req": ["G2"],
                    "formula": {
                        "op": "ag",
                        "arg": {
                            "op": "implies",
                            "lhs": {"op": "atom", "atom": {"kind": "var_cmp", "resource": "main::total", "op": ">=", "value": 0}},
                            "rhs": {"op": "af", "arg": {"op": "atom", "atom": {"kind": "function_completed", "function": "main::w1"}}},
                        },
                    },
                },
            ],
        },
    }


def _sample_scir(*, reverse_w2_locks: bool = False) -> dict:
    w2_locks = ["main::lock_b", "main::lock_a"] if reverse_w2_locks else ["main::lock_a", "main::lock_b"]
    return {
        "program": "account_transfer_plan",
        "version": "5.0.0",
        "entry": "main::main",
        "modules": [{
            "name": "main",
            "req": ["G1", "G2"],
            "provides": {"resources": ["lock_a", "lock_b", "total"], "functions": ["main", "w1", "w2"]},
            "requires": {"resources": [], "functions": []},
            "resources": [
                {"name": "lock_a", "kind": "sync", "type": "Mutex", "mode": "Sync", "req": ["G1"]},
                {"name": "lock_b", "kind": "sync", "type": "Mutex", "mode": "Sync", "req": ["G1"]},
                {"name": "total", "kind": "var", "type": "Var", "base": {"Int": [0, 10]}, "init": 2, "req": ["G1"]},
            ],
            "protection": [{"var": "total", "lock": "lock_a"}],
            "functions": [
                {
                    "name": "main",
                    "kind": "normal",
                    "structured_body": [
                        {"id": "b_scope", "kind": "scope", "funcs": ["main::w1", "main::w2"], "req": ["G1"]},
                        {"id": "b_ret", "kind": "return"},
                    ],
                },
                {
                    "name": "w1",
                    "kind": "normal",
                    "form": "closure",
                    "structured_body": [
                        {
                            "id": "b_l1_outer",
                            "kind": "lock_guard",
                            "resource": "main::lock_a",
                            "req": ["G1"],
                            "body": [{
                                "id": "b_l1_inner",
                                "kind": "lock_guard",
                                "resource": "main::lock_b",
                                "req": ["G1"],
                                "body": [{
                                    "id": "h_w1",
                                    "kind": "seq_hole",
                                    "desc": "Pure step for w1",
                                    "reads": [],
                                    "writes": [],
                                    "updates_modeled": [],
                                    "expected_type": "i64",
                                    "req": ["G3"],
                                }],
                            }],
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
                            "id": "b_l2_outer",
                            "kind": "lock_guard",
                            "resource": w2_locks[0],
                            "req": ["G1"],
                            "body": [{
                                "id": "b_l2_inner",
                                "kind": "lock_guard",
                                "resource": w2_locks[1],
                                "req": ["G1"],
                                "body": [{
                                    "id": "h_w2",
                                    "kind": "seq_hole",
                                    "desc": "Pure step for w2",
                                    "reads": [],
                                    "writes": [],
                                    "updates_modeled": [],
                                    "expected_type": "i64",
                                    "req": ["G3"],
                                }],
                            }],
                        },
                        {"id": "b_ret2", "kind": "return"},
                    ],
                },
            ],
        }],
    }


def _valid_plan_md(title: str = "Concurrent Transfer") -> str:
    return (
        f"# {title}\n\n"
        "## Summary & Scope\nVerified concurrent transfer with pure computation holes.\n\n"
        "## Explicit Engineering Assumptions\n"
        "| ID | Dimension | Default | Rationale |\n"
        "| :--- | :--- | :--- | :--- |\n"
        "| A1 | workers | 2 | Bounded |\n\n"
        "## Architecture & Concurrency Flow\n"
        "```mermaid\nflowchart LR\n  main --> w1\n  main --> w2\n```\n\n"
        "## Sequential Implementation Holes\n- `h_w1`, `h_w2`: pure step\n\n"
        "## Formal Verification Verdict\n- Status: `PASS`\n"
    )


class IntentContractAndMarkdownValidatorTests(unittest.TestCase):
    def test_intent_contract_non_vacuous_and_grounding(self):
        raw = _sample_intent_json()
        intent = IntentContract.from_raw(raw, source_nl="Two workers transfer safely.")
        intent.contract = ensure_implication_non_vacuous(intent.contract)
        self.assertEqual(len(intent.assumptions), 2)
        self.assertEqual(intent.goal_map()["G1"], "No deadlocks across locks")
        report = validate_contract_sanity(intent.contract, intent.to_validation_context())
        self.assertTrue(report.ok, report.as_dict())
        self.assertTrue(intent.contract["properties"][1]["non_vacuous"])
        expl = explain_contract_data(intent.contract).as_dict()
        self.assertEqual(len(expl["properties"]), 2)

    def test_validate_plan_markdown_checks_sections_and_mermaid(self):
        self.assertEqual(validate_plan_markdown(_valid_plan_md()), [])
        issues = validate_plan_markdown("<div>HTML not allowed</div>\nNo diagrams here.\n")
        self.assertGreaterEqual(len(issues), 2)


class VerifiedPlanWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.binary = real_binary()
        if self.binary is None:
            self.skipTest("concir-backend binary not found (set CONCIR_BACKEND)")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.client = ConcirClient(self.binary, workdir=self.root / "backend-calls", timeout=60.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_create_plan_repair_loop_revise_and_build_gate(self):
        plan_dir = self.root / "plan"
        intent_prov = ScriptedProvider([{"text": json.dumps(_sample_intent_json(workers=2))}])
        # Round 1 has reverse locks (AB-BA deadlock -> caught by explore); disable deterministic repair to verify LLM repair loop runs.
        scir_prov = ScriptedProvider([{"text": json.dumps(_sample_scir(reverse_w2_locks=True))}])
        repair_prov = ScriptedProvider([{"text": json.dumps(_sample_scir(reverse_w2_locks=False))}])
        bp_prov = ScriptedProvider([{"text": _valid_plan_md("Concurrent Transfer (2 workers)")}])

        bundle = create_plan(
            "Build two concurrent transfer workers moving money between account A and B without deadlock.",
            client=self.client,
            out_dir=plan_dir,
            intent_provider=intent_prov,
            scir_provider=scir_prov,
            repair_provider=repair_prov,
            blueprint_provider=bp_prov,
            enable_deterministic_repair=False,
        )
        self.assertEqual(bundle.proof_summary.status, "PASS")
        self.assertTrue(bundle.proof_summary.complete)
        self.assertEqual(bundle.proof_summary.repair_mode, "llm_repair")
        self.assertEqual(len(repair_prov.calls), 1)
        self.assertFalse(bundle.approved)
        self.assertTrue((plan_dir / "plan.md").is_file())
        trace_summary = json.loads((plan_dir / "llm_trace" / "trace_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(trace_summary["total_calls"], 4)

        # Unapproved plan is blocked from Stage 3-4 build.
        unapproved = build_approved_plan(
            plan_dir,
            client=self.client,
            out_dir=self.root / "build-unapproved",
            hole_provider=ScriptedProvider([]),
            static_verifier=CompositeStaticVerifier([AstHolePurityPlugin()]),
        )
        self.assertEqual(unapproved.status, "failed")
        self.assertIn("not yet approved", unapproved.error or "")

        # Hash-tampered plan is rejected even if approved=True.
        tampered_dir = self.root / "tampered"
        reloaded = PlanBundle.load(plan_dir)
        reloaded.approved = True
        reloaded.plan_hash = "0" * 64
        reloaded.save(tampered_dir)
        tampered = build_approved_plan(
            tampered_dir,
            client=self.client,
            out_dir=self.root / "build-tampered",
            hole_provider=ScriptedProvider([]),
            static_verifier=CompositeStaticVerifier([AstHolePurityPlugin()]),
        )
        self.assertEqual(tampered.status, "failed")
        self.assertIn("hash mismatch", tampered.error or "")

        # Revise plan in NL -> resets approval and re-verifies.
        approved_first = approve_plan(plan_dir)
        rev_dir = self.root / "plan-rev"
        revised = revise_plan(
            approved_first,
            "Rename title to Revised Transfer and keep 2 workers",
            client=self.client,
            out_dir=rev_dir,
            intent_provider=ScriptedProvider([{"text": json.dumps(_sample_intent_json(workers=2))}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir(reverse_w2_locks=False))}]),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md("Revised Transfer")}]),
        )
        self.assertFalse(revised.approved)
        self.assertEqual(revised.revision_history, ["Rename title to Revised Transfer and keep 2 workers"])

        # Escalation in build without auto_escalate_replan returns needs_plan_reapproval.
        escalate_res = build_approved_plan(
            revised,
            client=self.client,
            out_dir=self.root / "build-esc",
            approve=True,
            hole_provider=ScriptedProvider([{"text": json.dumps({"escalate": "Need dynamic lock order"})}]),
            static_verifier=CompositeStaticVerifier([AstHolePurityPlugin()]),
        )
        self.assertEqual(escalate_res.status, "needs_plan_reapproval")

        # Approved clean build reaches verified!
        ok_res = build_approved_plan(
            revised,
            client=self.client,
            out_dir=self.root / "build-ok",
            approve=True,
            hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "1", "h_w2": "2"})}]),
            static_verifier=CompositeStaticVerifier([AstHolePurityPlugin()]),
        )
        self.assertEqual(ok_res.status, "verified", ok_res.error)
        self.assertTrue((Path(ok_res.out_dir) / "llm_trace" / "trace_summary.json").is_file())

        # One-shot NL E2E works end-to-end as well.
        e2e_res = run_e2e_pipeline(
            nl_spec="Two transfer workers with ordered locks",
            client=self.client,
            out_dir=self.root / "e2e-nl",
            intent_provider=ScriptedProvider([{"text": json.dumps(_sample_intent_json(workers=2))}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(_sample_scir(reverse_w2_locks=False))}]),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md()}]),
            hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "1", "h_w2": "2"})}]),
            static_verifier=CompositeStaticVerifier([AstHolePurityPlugin()]),
        )
        self.assertEqual(e2e_res.status, "verified", e2e_res.error)

    def test_subtask_decomposition_and_step2_to_step1_contract_backtracking(self) -> None:
        from concplan.planning import IntentContract, SubtaskSpec, render_fallback_plan_markdown

        first_intent = _sample_intent_json(workers=2)
        revised_intent = _sample_intent_json(workers=2)
        revised_intent["subtasks"] = [
            {
                "id": "T1",
                "title": "Domain schema and balance state",
                "kind": "domain_types",
                "target_role": "shared_domain",
                "intra_task_logic": "Define account state and balance bounds",
                "inter_task_protocol": "Shared via SafeLock<i32> handles to workers",
                "depends_on": [],
                "goals": ["G1"],
            },
            {
                "id": "T2",
                "title": "Worker 1 ordered transfer",
                "kind": "concurrent_role",
                "target_role": "worker_1",
                "intra_task_logic": "Acquire lock a then b, debit a and credit b",
                "inter_task_protocol": "Respect global lock order a < b",
                "depends_on": ["T1"],
                "goals": ["G1"],
            },
            {
                "id": "T3",
                "title": "Worker 2 ordered transfer",
                "kind": "concurrent_role",
                "target_role": "worker_2",
                "intra_task_logic": "Acquire lock a then b, debit a and credit b",
                "inter_task_protocol": "Respect global lock order a < b",
                "depends_on": ["T1"],
                "goals": ["G1"],
            },
        ]

        # Ensure fallback subtasks derive automatically when omitted, and explicit subtasks preserve order.
        default_ic = IntentContract.from_raw(first_intent, source_nl="Two workers")
        self.assertGreaterEqual(len(default_ic.subtasks), 1)
        self.assertTrue(all(isinstance(s, SubtaskSpec) for s in default_ic.subtasks))

        seen_intent_prompts: list[str] = []

        class RecordingIntentProvider:
            def __init__(self) -> None:
                self._responses = [json.dumps(first_intent), json.dumps(revised_intent)]

            def propose(self, req: object) -> object:
                from concplan.core.providers import CandidateResponse

                seen_intent_prompts.append(getattr(req, "requirements", ""))
                return CandidateResponse(text=self._responses.pop(0), source="scripted", provider="scripted")

        bundle = create_plan(
            "Two workers transfer balance safely",
            client=self.client,
            out_dir=self.root / "backtrack-plan",
            intent_provider=RecordingIntentProvider(),
            scir_provider=ScriptedProvider(
                [
                    {"text": json.dumps({"unrealizable": {"reason": "Contract goals require lock relaxation"}})},
                    {"text": json.dumps(_sample_scir(reverse_w2_locks=False))},
                ]
            ),
            blueprint_provider=ScriptedProvider([{"text": "# short invalid"}]),
            max_replan_rounds=1,
            enable_deterministic_repair=False,
        )

        self.assertEqual(len(seen_intent_prompts), 2)
        self.assertIn("<contract_backtrack_feedback>", seen_intent_prompts[1])
        self.assertIn("Contract goals require lock relaxation", seen_intent_prompts[1])
        self.assertEqual(bundle.proof_summary.repair_mode, "contract_backtrack")
        self.assertEqual([s.id for s in bundle.intent.subtasks], ["T1", "T2", "T3"])
        self.assertIn("Subtask Decomposition & Stepwise Refinement Plan", bundle.plan_md)
        self.assertIn("`T2`", bundle.plan_md)

    def test_stepwise_subtask_code_refinement_repairs_domain_type_before_workers(self) -> None:
        import re
        from concplan.code_verify.static_verify import O3DataGuardPlugin, SpnMirRefinementPlugin
        from concplan.core.providers import CandidateResponse
        from concplan.core.toolchain import find_spn

        if find_spn() is None:
            self.skipTest("live spn binary not built")

        intent = _sample_intent_json(workers=2)
        intent["subtasks"] = [
            {
                "id": "T1",
                "name": "shared_domain",
                "title": "Domain types and trait bounds",
                "kind": "domain_types",
                "target_types": ["TransferNote"],
                "intra_task_logic": "Define TransferNote with Clone and Default",
                "inter_task_protocol": "Exported via src/domain.rs",
                "goals": ["G3"],
            },
            {
                "id": "T2",
                "name": "worker_1",
                "title": "Worker 1 role",
                "kind": "concurrent_role",
                "target_functions": ["w1"],
                "intra_task_logic": "Acquire lock_a then lock_b and run pure step",
                "inter_task_protocol": "Strict lock order lock_a -> lock_b",
                "goals": ["G1"],
            },
            {
                "id": "T3",
                "name": "worker_2",
                "title": "Worker 2 role",
                "kind": "concurrent_role",
                "target_functions": ["w2"],
                "intra_task_logic": "Acquire lock_a then lock_b and run pure step",
                "inter_task_protocol": "Strict lock order lock_a -> lock_b",
                "goals": ["G1"],
            },
        ]
        scir = _sample_scir(reverse_w2_locks=False)
        scir["modules"][0]["types"] = [
            {"name": "TransferNote", "ty": {"Hole": {"description": "Pure transfer note", "req": ["G3"]}}}
        ]

        plan_dir = self.root / "plan-stepwise"
        bundle = create_plan(
            "Two workers with domain note type and ordered locks",
            client=self.client,
            out_dir=plan_dir,
            intent_provider=ScriptedProvider([{"text": json.dumps(intent)}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(scir)}]),
            blueprint_provider=ScriptedProvider([{"text": _valid_plan_md("Stepwise Transfer")}]),
            approve=True,
        )

        prompts_seen: list[str] = []
        th_attempts = {"count": 0}
        test_case = self

        class BoundStepwiseProvider:
            def propose(self, req: object) -> CandidateResponse:
                prompt = str(getattr(req, "requirements", ""))
                prompts_seen.append(prompt)
                if "### type_hole `th1`" in prompt:
                    attempt = th_attempts["count"]
                    th_attempts["count"] += 1
                    if attempt == 0:
                        return CandidateResponse(
                            text=json.dumps({"th1": "pub struct TransferNote {\n    pub tag: i64,\n}"}),
                            source="scripted",
                            provider="scripted",
                        )
                    return CandidateResponse(
                        text=json.dumps(
                            {
                                "th1": (
                                    "#[derive(Clone, Debug, Default, PartialEq)]\n"
                                    "pub struct TransferNote {\n"
                                    "    pub tag: i64,\n"
                                    "}"
                                )
                            }
                        ),
                        source="scripted",
                        provider="scripted",
                    )
                fn_match = re.search(
                    r"### fn_hole `(?P<fid>fn_[^`]+)` \(`main::(?P<fname>\w+)`, file `[^`]+`, sig `(?P<sig>[^`]+)`",
                    prompt,
                )
                test_case.assertIsNotNone(fn_match, prompt)
                fid = fn_match.group("fid")
                sig = fn_match.group("sig")
                test_case.assertIn("<verified_domain_types>", prompt)
                test_case.assertIn("#[derive(Clone, Debug, Default, PartialEq)]", prompt)
                test_case.assertIn("pub(crate) struct Shared", prompt)
                fa = re.search(r"pub\s+(r_\w*lock_a)\s*:", prompt)
                fb = re.search(r"pub\s+(r_\w*lock_b)\s*:", prompt)
                field_a = fa.group(1) if fa else "r_main__lock_a"
                field_b = fb.group(1) if fb else "r_main__lock_b"
                body = (
                    f"{sig} {{\n"
                    f"    let _g_lock_a = shared.{field_a}.lock().unwrap();\n"
                    f"    let _g_lock_b = shared.{field_b}.lock().unwrap();\n"
                    "    let _note = crate::domain::TransferNote { tag: 1 };\n"
                    "}\n"
                )
                return CandidateResponse(
                    text=json.dumps({fid: body}),
                    source="scripted",
                    provider="scripted",
                )

        res = build_approved_plan(
            bundle,
            client=self.client,
            out_dir=self.root / "build-stepwise",
            approve=True,
            hole_provider=BoundStepwiseProvider(),
            static_verifier=CompositeStaticVerifier([
                AstHolePurityPlugin(),
                O3DataGuardPlugin(),
                SpnMirRefinementPlugin(client=self.client),
            ]),
            codegen_mode="anchor",
            taskwise=True,
        )
        self.assertEqual(res.status, "verified", f"{res.error} / {res.static_report}")
        self.assertEqual(th_attempts["count"], 2)
        self.assertGreaterEqual(len(res.subtask_reports), 3)
        self.assertEqual(res.subtask_reports[0]["subtask_id"], "T1")
        self.assertEqual(res.subtask_reports[0]["rounds_used"], 2)
        self.assertEqual(res.subtask_reports[0]["status"], "intra_task_passed")
        self.assertIsNotNone(res.manifest)
        self.assertIn("subtask_refinement", res.manifest)
        self.assertEqual(len(prompts_seen), 4)
