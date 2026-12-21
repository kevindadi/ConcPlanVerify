"""Integration tests for Module 3 & 4: ConstraintPattern, Health, ReqIR, and Dual-Net Design Refinement."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.__main__ import main as cli_main
from concplan.code_verify.static_verify import AstHolePurityPlugin, CompositeStaticVerifier
from concplan.core.concir_client import ConcirClient
from concplan.core.providers import ScriptedProvider
from concplan.core.toolchain import find_concir_backend
from concplan.formalize import (
    ensure_implication_non_vacuous,
    explain_contract_data,
    validate_contract_sanity,
)
from concplan.formalize.models import GroundedEntities
from concplan.mcp import create_server
from concplan.pipeline.e2e_pipeline import run_e2e_pipeline
from concplan.planning import GoalItem, IntentContract, ScopeSpec


def _pc_req_ir() -> dict:
    return {
        "schema": "concir-req-ir/1",
        "name": "pc_req",
        "roles": [
            {
                "name": "producer",
                "instances": 1,
                "init_state": "ready",
                "states": ["ready", "done"],
                "terminal_states": ["done"],
                "req": ["R1"],
            },
            {
                "name": "consumer",
                "instances": 1,
                "init_state": "waiting",
                "states": ["waiting", "done"],
                "terminal_states": ["done"],
                "req": ["R2"],
            },
        ],
        "state_vars": [
            {"name": "items", "type": {"Int": [0, 1]}, "init": 0, "req": ["R1", "R2"]},
        ],
        "milestones": [
            {"name": "item_produced", "description": "Producer emits item", "req": ["R1"]},
            {"name": "item_consumed", "description": "Consumer handles item", "req": ["R2"]},
        ],
        "steps": [
            {
                "id": "p_produce",
                "role": "producer",
                "from_state": "ready",
                "to_state": "done",
                "guard": "items == 0",
                "updates": [{"target": "items", "expr": "items + 1"}],
                "milestone": "item_produced",
                "req": ["R1"],
            },
            {
                "id": "c_consume",
                "role": "consumer",
                "from_state": "waiting",
                "to_state": "done",
                "guard": "items == 1",
                "updates": [{"target": "items", "expr": "items - 1"}],
                "milestone": "item_consumed",
                "req": ["R2"],
            },
        ],
    }


def _pc_scir_design(*, include_consumed_ms: bool = True, wrong_order: bool = False) -> dict:
    c_extra = (
        [{"id": "c_bad", "kind": "nop", "milestone": "item_consumed"}]
        if wrong_order
        else []
    )
    consume_stmt: dict = {
        "id": "c_hole",
        "kind": "stmt",
        "req": ["R2"],
        "op": {
            "kind": "seq_hole",
            "id": "h_consume",
            "desc": "consume item",
            "reads": ["items"],
            "writes": ["items"],
            "updates_modeled": [{"target": "items", "expr": "items - 1"}],
            "expected_type": "()",
        },
    }
    if include_consumed_ms and not wrong_order:
        consume_stmt["milestone"] = "item_consumed"

    return {
        "program": "pc_design",
        "version": "4.0.0",
        "entry": "main::main",
        "modules": [
            {
                "name": "main",
                "resources": [
                    {"name": "mtx", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "cv", "kind": "sync", "type": "Condvar", "mode": "Sync"},
                    {
                        "name": "items",
                        "kind": "var",
                        "type": "Var",
                        "base": {"Int": [0, 1]},
                        "init": 0,
                    },
                ],
                "protection": [{"var": "items", "lock": "mtx"}],
                "functions": [
                    {
                        "name": "producer",
                        "kind": "normal",
                        "form": "closure",
                        "req": ["R1"],
                        "structured_body": [
                            {
                                "id": "p_lg",
                                "kind": "lock_guard",
                                "resource": "mtx",
                                "body": [
                                    {
                                        "id": "p_hole",
                                        "kind": "stmt",
                                        "milestone": "item_produced",
                                        "req": ["R1"],
                                        "op": {
                                            "kind": "seq_hole",
                                            "id": "h_produce",
                                            "desc": "produce item",
                                            "reads": ["items"],
                                            "writes": ["items"],
                                            "updates_modeled": [
                                                {"target": "items", "expr": "items + 1"}
                                            ],
                                            "expected_type": "()",
                                        },
                                    },
                                    {"id": "p_sig", "kind": "condvar_notify_all", "condvar": "cv"},
                                ],
                            }
                        ],
                    },
                    {
                        "name": "consumer",
                        "kind": "normal",
                        "form": "closure",
                        "req": ["R2"],
                        "structured_body": c_extra
                        + [
                            {
                                "id": "c_lg",
                                "kind": "lock_guard",
                                "resource": "mtx",
                                "body": [
                                    {
                                        "id": "c_wait",
                                        "kind": "while_wait",
                                        "cond": "items == 0",
                                        "condvar": "cv",
                                        "lock": "mtx",
                                        "body": [],
                                    },
                                    consume_stmt,
                                ],
                            }
                        ],
                    },
                    {
                        "name": "main",
                        "kind": "normal",
                        "structured_body": [
                            {"id": "m_sc", "kind": "scope", "funcs": ["producer", "consumer"]}
                        ],
                    },
                ],
            }
        ],
    }


def _pc_contract() -> dict:
    return {
        "name": "pc-contract",
        "properties": [
            {
                "kind": "health",
                "id": "p_health",
                "checks": ["deadlock", "lost_wakeup", "data_race"],
                "req": ["R1", "R2"],
            },
            {
                "kind": "pattern",
                "id": "p_order",
                "pattern": "precedence",
                "effect": {"kind": "milestone_reached", "milestone": "item_consumed"},
                "cause": {"kind": "milestone_reached", "milestone": "item_produced"},
                "req": ["R2"],
            },
        ],
        "preserved": [
            {
                "kind": "reachable",
                "description": "consumer reaches item_consumed",
                "goal": {"kind": "milestone_reached", "milestone": "item_consumed"},
                "req": ["R2"],
            }
        ],
    }


class PatternAndMilestoneOfflineTests(unittest.TestCase):
    def test_patterns_health_and_milestone_sanity_and_explain(self):
        contract = ensure_implication_non_vacuous({
            "name": "all-patterns",
            "properties": [
                {"kind": "health", "id": "p_h", "checks": ["deadlock", "lost_wakeup", "data_race"], "req": ["R1"]},
                {"kind": "pattern", "id": "p_alw", "pattern": "always", "cond": {"kind": "var_cmp", "resource": "items", "op": "<=", "value": 1}, "req": ["R1"]},
                {"kind": "pattern", "id": "p_exc", "pattern": "exclude", "preds": [{"kind": "mutex_free", "resource": "mtx"}, {"kind": "mutex_held", "resource": "mtx"}], "req": ["R1"]},
                {"kind": "pattern", "id": "p_max", "pattern": "at_most", "conds": [{"kind": "var_eq", "resource": "items", "value": 1}], "max": 1, "req": ["R1"]},
                {"kind": "pattern", "id": "p_pre", "pattern": "precedence", "effect": {"kind": "milestone_reached", "milestone": "item_consumed"}, "cause": {"kind": "milestone_reached", "milestone": "item_produced"}, "req": ["R2"]},
                {"kind": "pattern", "id": "p_trg", "pattern": "triggers", "cause": {"kind": "milestone_reached", "milestone": "item_produced"}, "effect": {"kind": "milestone_reached", "milestone": "item_consumed"}, "req": ["R2"]},
                {"kind": "pattern", "id": "p_rch", "pattern": "can_reach", "goal": {"kind": "milestone_reached", "milestone": "item_produced"}, "req": ["R1"]},
                {"kind": "pattern", "id": "p_acr", "pattern": "always_can_reach", "goal": {"kind": "var_eq", "resource": "items", "value": 0}, "req": ["R2"]},
            ],
        })
        self.assertTrue(contract["properties"][4]["non_vacuous"])
        self.assertTrue(contract["properties"][5]["non_vacuous"])

        vctx = {
            "entities": {
                "roles": ["producer", "consumer"],
                "resources": ["mtx", "cv", "items"],
                "milestones": ["item_produced", "item_consumed"],
            },
            "clauses": [
                {"id": "R1", "verifiable": True},
                {"id": "R2", "verifiable": True},
            ],
        }
        sanity = validate_contract_sanity(contract, vctx)
        self.assertTrue(sanity.ok, sanity.as_dict())

        exp = explain_contract_data(contract)
        rendered = exp.render_markdown()
        self.assertIn("Pattern(precedence)", rendered)
        self.assertIn("Verify concurrency health obligations", rendered)
        self.assertIn("item_produced", rendered)

        # Ungrounded milestone fails sanity when entities.milestones is declared.
        bad_contract = {
            "name": "bad-ms",
            "properties": [
                {
                    "kind": "pattern",
                    "id": "p_bad",
                    "pattern": "can_reach",
                    "goal": {"kind": "milestone_reached", "milestone": "unknown_ms"},
                }
            ],
        }
        bad_sanity = validate_contract_sanity(bad_contract, vctx)
        self.assertFalse(bad_sanity.ok)
        self.assertTrue(any(i.code == "ungrounded_milestone" for i in bad_sanity.errors))


class LiveTwoNetRefinementTests(unittest.TestCase):
    """Retired legacy ReqIR two-net commands return explicit placeholders under unified concverify."""

    def setUp(self):
        self.binary = find_concir_backend()
        if self.binary is None:
            self.skipTest("concverify binary not found")
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.client = ConcirClient(self.binary, workdir=self.root / "calls", timeout=60.0)

    def tearDown(self):
        self._tmp.cleanup()

    def test_retired_two_net_commands_return_explicit_placeholder(self):
        req_ir = _pc_req_ir()
        res_req = self.client.check_req(req_ir)
        self.assertEqual((res_req.kind, res_req.status), ("semantic", "unsupported"))
        self.assertTrue((res_req.payload or {}).get("retired"))

        res_vd = self.client.verify_design(req_ir, _pc_scir_design())
        self.assertEqual((res_vd.kind, res_vd.status), ("semantic", "unsupported"))
        self.assertTrue((res_vd.payload or {}).get("retired"))

        server = create_server(workdir=self.root / "mcp")
        resp1 = server.handle_message({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "concplan_check_req", "arguments": {"req_ir": req_ir}},
        })
        p1 = resp1["result"]["structuredContent"]
        self.assertEqual(p1["status"], "unsupported")
        self.assertTrue(p1["report"].get("retired"))

        resp2 = server.handle_message({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "concplan_verify_design",
                "arguments": {"req_ir": req_ir, "program": _pc_scir_design()},
            },
        })
        p2 = resp2["result"]["structuredContent"]
        self.assertEqual(p2["status"], "unsupported")
        self.assertTrue(p2["report"].get("retired"))
