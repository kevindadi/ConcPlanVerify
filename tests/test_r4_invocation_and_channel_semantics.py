"""R4 P0-2 regression tests: per-invocation BeforeCompletion and ChannelDelivery semantics."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_concir_backend


def _explore(client: ConcirClient, prog: dict, contract: dict, *, engine: str = "petri", no_por: bool = False) -> dict:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        p = root / "prog.json"
        c = root / "contract.json"
        p.write_text(json.dumps(prog), encoding="utf-8")
        c.write_text(json.dumps(contract), encoding="utf-8")
        res = client.explore(p, c, engine=engine, no_por=no_por)
        return res.payload or {}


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
        return client.verify_refinement(sp, im, contract_path=ct, out_path=out).payload or {}


def _make_two_inv_prog(first_mode: int, second_mode: int) -> dict:
    return {
        "program": f"two_inv_{first_mode}_{second_mode}",
        "version": "4.0.0",
        "entry": "main::main",
        "modules": [
            {
                "name": "main",
                "resources": [
                    {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                    {"name": "mode", "kind": "var", "type": "Var", "base": {"Int": [0, 2]}, "init": 1},
                ],
                "functions": [
                    {
                        "name": "w1",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "branch", "cond": "mode == 1", "then": "s2", "else": "s6"},
                            {"sid": "s2", "kind": "mutex_lock", "resource": "a"},
                            {"sid": "s3", "kind": "mutex_lock", "resource": "b"},
                            {"sid": "s4", "kind": "mutex_unlock", "resource": "b"},
                            {"sid": "s5", "kind": "mutex_unlock", "resource": "a"},
                            {"sid": "s6", "kind": "return"},
                        ],
                    },
                    {
                        "name": "main",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "write_shared", "resource": "mode", "expr": str(first_mode)},
                            {"sid": "s2", "kind": "call", "func": "w1"},
                            {"sid": "s3", "kind": "write_shared", "resource": "mode", "expr": str(second_mode)},
                            {"sid": "s4", "kind": "call", "func": "w1"},
                            {"sid": "s5", "kind": "return"},
                        ],
                    },
                ],
            }
        ],
    }


def _make_steal_resend_prog(resend_val: int) -> dict:
    return {
        "program": f"steal_resend_{resend_val}",
        "version": "4.0.0",
        "entry": "main::main",
        "modules": [
            {
                "name": "main",
                "resources": [
                    {"name": "q", "kind": "sync", "type": "Channel", "mode": "Sync", "base": {"Int": [0, 10]}, "capacity": 1},
                    {"name": "v_out", "kind": "var", "type": "Var", "base": {"Int": [0, 10]}, "init": 0},
                    {"name": "v_tmp", "kind": "var", "type": "Var", "base": {"Int": [0, 10]}, "init": 0},
                ],
                "functions": [
                    {
                        "name": "producer",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "channel_send", "channel": "q", "value": "1"},
                            {"sid": "s2", "kind": "return"},
                        ],
                    },
                    {
                        "name": "consumer",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "channel_recv", "channel": "q", "dst": "v_out"},
                            {"sid": "s2", "kind": "return"},
                        ],
                    },
                    {
                        "name": "main",
                        "kind": "normal",
                        "body": [
                            {"sid": "s1", "kind": "spawn", "func": "producer", "handle": "h1"},
                            {"sid": "s2", "kind": "channel_recv", "channel": "q", "dst": "v_tmp"},
                            {"sid": "s3", "kind": "channel_send", "channel": "q", "value": str(resend_val)},
                            {"sid": "s4", "kind": "spawn", "func": "consumer", "handle": "h2"},
                            {"sid": "s5", "kind": "join", "handle": "h1"},
                            {"sid": "s6", "kind": "join", "handle": "h2"},
                            {"sid": "s7", "kind": "return"},
                        ],
                    },
                ],
            }
        ],
    }


class TestR4InvocationAndChannelSemantics(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        binary = find_concir_backend()
        if binary is None:
            raise unittest.SkipTest("concir-backend binary unavailable")
        cls._tmp = tempfile.TemporaryDirectory()
        cls.client = ConcirClient(binary, workdir=Path(cls._tmp.name) / "calls")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_per_invocation_vs_legacy_execution_scope(self) -> None:
        per_inv_c = {
            "name": "per_inv",
            "properties": [
                {
                    "id": "G3",
                    "kind": "before_completion",
                    "scope": "per_invocation",
                    "witness": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                    "completion": {"kind": "function_completed", "function": "main::w1"},
                }
            ],
        }
        exec_c = {
            "name": "exec",
            "properties": [
                {
                    "id": "G3",
                    "kind": "before_completion",
                    "scope": "execution",
                    "witness": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
                    "completion": {"kind": "function_completed", "function": "main::w1"},
                }
            ],
        }
        for eng in ("petri", "interp"):
            # Both succeed -> PASS
            self.assertEqual(_explore(self.client, _make_two_inv_prog(1, 1), per_inv_c, engine=eng)["outcome"], "PASS")
            # 1st skips -> FAIL
            self.assertEqual(_explore(self.client, _make_two_inv_prog(0, 1), per_inv_c, engine=eng)["outcome"], "FAIL")
            # 2nd skips -> FAIL under per_invocation, PASS under legacy execution scope
            self.assertEqual(_explore(self.client, _make_two_inv_prog(1, 0), per_inv_c, engine=eng)["outcome"], "FAIL")
            self.assertEqual(_explore(self.client, _make_two_inv_prog(1, 0), exec_c, engine=eng)["outcome"], "PASS")
            # Check POR disabled reason is recorded transparently.
            rep = _explore(self.client, _make_two_inv_prog(1, 1), per_inv_c, engine=eng, no_por=False)
            self.assertFalse(rep["por_effective"])

    def test_channel_delivery_steal_resend_and_value_binding(self) -> None:
        cd_val1 = {
            "name": "cd1",
            "properties": [
                {
                    "id": "cd",
                    "kind": "channel_delivery",
                    "channel": "main::q",
                    "sender": "main::producer",
                    "receiver": "main::consumer",
                    "expected_value": 1,
                }
            ],
        }
        cd_val9 = {
            "name": "cd9",
            "properties": [
                {
                    "id": "cd",
                    "kind": "channel_delivery",
                    "channel": "main::q",
                    "sender": "main::producer",
                    "receiver": "main::consumer",
                    "expected_value": 9,
                }
            ],
        }
        legacy_seq = {
            "name": "seq",
            "properties": [
                {
                    "id": "seq",
                    "kind": "action_sequence",
                    "mode": "subsequence",
                    "steps": [
                        {"op": "channel_send", "function": "main::producer", "resource": "main::q"},
                        {"op": "channel_recv", "function": "main::consumer", "resource": "main::q"},
                    ],
                }
            ],
        }
        # Steal & resend different value (7) and same value (1): legacy seq PASSES, channel_delivery FAILS!
        for rval in (7, 1):
            prog = _make_steal_resend_prog(rval)
            self.assertEqual(_explore(self.client, prog, legacy_seq)["outcome"], "PASS")
            for eng in ("petri", "interp"):
                rep = _explore(self.client, prog, cd_val1, engine=eng)
                self.assertEqual(rep["outcome"], "FAIL", f"rval={rval} eng={eng}")
                self.assertFalse(rep["por_effective"])

        # init v_out = 9, receives 1 -> MUST FAIL expected_value = 9
        init9_recv1 = {
            "program": "init9_recv1",
            "version": "4.0.0",
            "entry": "main::main",
            "modules": [
                {
                    "name": "main",
                    "resources": [
                        {"name": "q", "kind": "sync", "type": "Channel", "mode": "Sync", "base": {"Int": [0, 10]}, "capacity": 1},
                        {"name": "v_out", "kind": "var", "type": "Var", "base": {"Int": [0, 10]}, "init": 9},
                    ],
                    "functions": [
                        {"name": "producer", "kind": "normal", "body": [{"sid": "s1", "kind": "channel_send", "channel": "q", "value": "1"}, {"sid": "s2", "kind": "return"}]},
                        {"name": "consumer", "kind": "normal", "body": [{"sid": "s1", "kind": "channel_recv", "channel": "q", "dst": "v_out"}, {"sid": "s2", "kind": "return"}]},
                        {"name": "main", "kind": "normal", "body": [{"sid": "s1", "kind": "spawn", "func": "producer", "handle": "h1"}, {"sid": "s2", "kind": "spawn", "func": "consumer", "handle": "h2"}, {"sid": "s3", "kind": "join", "handle": "h1"}, {"sid": "s4", "kind": "join", "handle": "h2"}, {"sid": "s5", "kind": "return"}]},
                    ],
                }
            ],
        }
        # Receives 9 then overwrites v_out = 1 -> MUST PASS expected_value = 9
        recv9_overwrite1 = {
            "program": "recv9_overwrite1",
            "version": "4.0.0",
            "entry": "main::main",
            "modules": [
                {
                    "name": "main",
                    "resources": [
                        {"name": "q", "kind": "sync", "type": "Channel", "mode": "Sync", "base": {"Int": [0, 10]}, "capacity": 1},
                        {"name": "v_out", "kind": "var", "type": "Var", "base": {"Int": [0, 10]}, "init": 0},
                    ],
                    "functions": [
                        {"name": "producer", "kind": "normal", "body": [{"sid": "s1", "kind": "channel_send", "channel": "q", "value": "9"}, {"sid": "s2", "kind": "return"}]},
                        {"name": "consumer", "kind": "normal", "body": [{"sid": "s1", "kind": "channel_recv", "channel": "q", "dst": "v_out"}, {"sid": "s2", "kind": "write_shared", "resource": "v_out", "expr": "1"}, {"sid": "s3", "kind": "return"}]},
                        {"name": "main", "kind": "normal", "body": [{"sid": "s1", "kind": "spawn", "func": "producer", "handle": "h1"}, {"sid": "s2", "kind": "spawn", "func": "consumer", "handle": "h2"}, {"sid": "s3", "kind": "join", "handle": "h1"}, {"sid": "s4", "kind": "join", "handle": "h2"}, {"sid": "s5", "kind": "return"}]},
                    ],
                }
            ],
        }
        for eng in ("petri", "interp"):
            self.assertEqual(_explore(self.client, init9_recv1, cd_val9, engine=eng)["outcome"], "FAIL")
            self.assertEqual(_explore(self.client, recv9_overwrite1, cd_val9, engine=eng)["outcome"], "PASS")


if __name__ == "__main__":
    unittest.main()
