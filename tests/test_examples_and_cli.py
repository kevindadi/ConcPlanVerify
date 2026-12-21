"""Tests for v7 NL-only examples (`examples/`), typed sanity checks, and Plan -> Revise -> Build CLI."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from concplan.__main__ import main as cli_main
from concplan.code_verify import SpnMirRefinementPlugin
from concplan.core.client import ConcirClient
from concplan.formalize import GroundedEntities, validate_contract_sanity
from concplan.core.examples import (
    examples_summary,
    list_examples,
    load_example,
)
from concplan.planning import IntentContract
from tests._helpers import real_binary

EXPECTED_EXAMPLES = (
    "account_transfer",
    "batch_barrier",
    "config_cache",
    "connection_pool",
    "task_handoff",
    "visit_counter",
)
FORBIDDEN_LOWLEVEL_TOKENS = ("Mutex", "RwLock", "Condvar", "Channel", "TypeHole", "SeqHole", "main::")
FORBIDDEN_LEGACY_FILES = (
    "REQUIREMENTS.md",
    "requirements.json",
    "contract.json",
    "contract_explanation.json",
    "model.scir.json",
    "traceability_manifest.json",
    "verification_summary.json",
)


class ExamplesLoaderAndArtifactsTests(unittest.TestCase):
    def test_discovers_all_four_nl_only_examples(self):
        examples = list_examples()
        self.assertEqual([e.example_id for e in examples], list(EXPECTED_EXAMPLES))

        summary = examples_summary()
        self.assertEqual(summary["schema"], "concir-examples-summary/2")
        self.assertEqual(summary["total"], 6)
        self.assertEqual(
            [e["example_id"] for e in summary["examples"]],
            list(EXPECTED_EXAMPLES),
        )

    def test_each_example_contains_only_macro_spec_md(self):
        for name in EXPECTED_EXAMPLES:
            ex = load_example(name)
            spec_text = ex.load_spec_text()
            self.assertTrue(spec_text.strip(), f"{name} spec.md must not be empty")
            for tok in FORBIDDEN_LOWLEVEL_TOKENS:
                self.assertNotIn(
                    tok,
                    spec_text,
                    f"{name}/spec.md must stay macro-level (found '{tok}')",
                )
            for legacy in FORBIDDEN_LEGACY_FILES:
                self.assertFalse(
                    (ex.directory / legacy).exists(),
                    f"legacy file {legacy} must be purged from examples/{name}",
                )


class TypedSymbolAndHoleErrorAttributionTests(unittest.TestCase):
    def test_resource_entity_compatibility_rejects_mutex_free_on_rwlock(self):
        intent = IntentContract.from_raw({
            "title": "cache",
            "summary": "Read-write cache",
            "goals": [
                {"id": "G1", "category": "safety", "verifiable": True, "description": "No deadlock."},
            ],
            "assumptions": [],
            "scope": {"verified_concurrency": ["RwLock acquisition"], "deferred_sequential": []},
            "entities": {
                "roles": ["reader", "writer"],
                "resources": [
                    {"name": "cache_lock", "kind": "RwLock", "domain": "Snapshot"},
                    {"name": "pending", "kind": "Var", "domain": "Int[0..=1]", "init": 0},
                ],
            },
            "contract": {"name": "placeholder", "properties": [{"kind": "deadlock_free", "id": "p_dl", "req": ["G1"]}]},
        })
        self.assertIsInstance(intent.entities, GroundedEntities)
        self.assertEqual(intent.entities.resources, ["cache_lock", "pending"])
        bad_contract = {
            "name": "cache",
            "properties": [
                {
                    "kind": "safety",
                    "id": "bad-rwlock-pred",
                    "invariant": {"kind": "mutex_free", "resource": "main::cache_lock"},
                    "req": ["G1"],
                }
            ],
        }
        report = validate_contract_sanity(bad_contract, intent.to_validation_context())
        self.assertFalse(report.ok)
        self.assertIn(
            "incompatible_resource_predicate",
            {i.code for i in report.issues},
        )

    def test_spn_plugin_attributes_rustc_compile_error_inside_hole_to_fail_hole(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skel = root / "skel"
            filled = root / "filled"
            (skel / "src").mkdir(parents=True)
            (filled / "src").mkdir(parents=True)
            (filled / "src/main.rs").write_text("fn main() {}\n", encoding="utf-8")
            spec = root / "spec.json"
            spec.write_text("{}", encoding="utf-8")
            cmap = filled / "codegen_filled.json"
            cmap.write_text(
                json.dumps({
                    "holes": [
                        {
                            "id": "h1",
                            "sid": "s2",
                            "req": ["R2"],
                            "file": "src/main.rs",
                            "start_line": 22,
                            "end_line": 25,
                        }
                    ],
                    "hole_ranges": {
                        "h1": {"file": "src/main.rs", "start_line": 22, "end_line": 25}
                    },
                    "type_holes": [],
                    "type_hole_ranges": {},
                }),
                encoding="utf-8",
            )
            fake_proc = subprocess.CompletedProcess(
                args=["cargo", "check"],
                returncode=101,
                stdout="",
                stderr=(
                    "error[E0308]: mismatched types\n"
                    "  --> src\\main.rs:23:30\n"
                    "   |\n"
                    "23 |     let _x: i64 = true;\n"
                ),
            )
            plugin = SpnMirRefinementPlugin(spn_binary=root / "fake-spn.exe")
            with (
                mock.patch("concplan.code_verify.mir_refinement.find_spn", return_value=root / "fake-spn.exe"),
                mock.patch("concplan.code_verify.mir_refinement.find_concir_backend", return_value=root / "fake-concir.exe"),
                mock.patch("concplan.code_verify.mir_refinement.subprocess.run", return_value=fake_proc),
            ):
                rep = plugin.verify(
                    skeleton_dir=skel,
                    filled_dir=filled,
                    spec_path=spec,
                    codegen_map_path=cmap,
                )
            self.assertEqual(rep.status, "fail_hole")
            self.assertEqual(rep.offending_holes, ["h1"])
            self.assertEqual(rep.violations[0].kind, "compile_error_in_hole")
            self.assertEqual(rep.violations[0].sid, "s2")

    def test_spn_plugin_attributes_assert_domain_bounds_error_to_type_hole(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skel = root / "skel"
            filled = root / "filled"
            (skel / "src").mkdir(parents=True)
            (filled / "src").mkdir(parents=True)
            (filled / "src/domain.rs").write_text("pub struct ArchiveRecord {}\n", encoding="utf-8")
            (filled / "src/main.rs").write_text("fn main() {}\n", encoding="utf-8")
            spec = root / "spec.json"
            spec.write_text("{}", encoding="utf-8")
            cmap = filled / "codegen_filled.json"
            cmap.write_text(
                json.dumps({
                    "holes": [],
                    "fn_holes": [],
                    "type_holes": [
                        {"id": "th2", "type_name": "ArchiveRecord", "file": "src/domain.rs", "start_line": 20, "end_line": 32, "req": ["G4"]}
                    ],
                    "type_hole_ranges": {
                        "th2": {"file": "src/domain.rs", "start_line": 20, "end_line": 32}
                    },
                }),
                encoding="utf-8",
            )
            fake_proc = subprocess.CompletedProcess(
                args=["cargo", "check"],
                returncode=101,
                stdout="",
                stderr=(
                    "error[E0277]: the trait bound `domain::ArchiveRecord: Clone` is not satisfied\n"
                    "  --> src\\domain.rs:48:63\n"
                    "   |\n"
                    "48 | const _: fn() = || { assert_domain_bounds::<ArchiveRecord>(); };\n"
                ),
            )
            plugin = SpnMirRefinementPlugin(spn_binary=root / "fake-spn.exe")
            with (
                mock.patch("concplan.code_verify.mir_refinement.find_spn", return_value=root / "fake-spn.exe"),
                mock.patch("concplan.code_verify.mir_refinement.find_concir_backend", return_value=root / "fake-concir.exe"),
                mock.patch("concplan.code_verify.mir_refinement.subprocess.run", return_value=fake_proc),
            ):
                rep = plugin.verify(
                    skeleton_dir=skel,
                    filled_dir=filled,
                    spec_path=spec,
                    codegen_map_path=cmap,
                )
            self.assertEqual(rep.status, "fail_hole")
            self.assertEqual(rep.offending_holes, ["th2"])
            self.assertEqual(rep.violations[0].kind, "compile_error_in_hole")
            self.assertIn("ArchiveRecord", rep.violations[0].message)


class UnifiedCliTests(unittest.TestCase):
    def test_cli_list_examples(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["list-examples"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["schema"], "concir-examples-summary/2")
        self.assertEqual(payload["total"], 6)
        ids = {e["example_id"] for e in payload["examples"]}
        self.assertEqual(ids, set(EXPECTED_EXAMPLES))

    def test_cli_plan_revise_and_build_scripted_with_example(self):
        binary = real_binary()
        if binary is None:
            raise unittest.SkipTest("concir-backend binary not found (set CONCIR_BACKEND)")

        intent_payload = {
            "title": "Concurrent Visit Counter",
            "summary": "Two worker threads safely increment a synchronized counter.",
            "goals": [
                {"id": "G1", "category": "safety", "verifiable": True, "description": "No deadlock and exact total c == 2."},
                {"id": "G2", "category": "liveness", "verifiable": True, "description": "Both workers complete."},
            ],
            "assumptions": [
                {"id": "A1", "dimension": "worker_count", "assumption": "2 concurrent workers (w1, w2)", "rationale": "Bounded exploration", "override_hint": "Ask for more workers"},
                {"id": "A2", "dimension": "sync_primitive", "assumption": "Single Mutex m protecting Var c", "rationale": "Exclusive increment", "override_hint": "Ask for atomics"},
            ],
            "scope": {
                "verified_concurrency": ["Mutex m acquisition and bounded c increment in w1, w2"],
                "deferred_sequential": [{"name": "h_w1", "kind": "seq_hole", "description": "Per-visit pure formatting"}],
            },
            "entities": {
                "roles": ["w1", "w2"],
                "resources": [
                    {"name": "m", "kind": "Mutex", "domain": "unit"},
                    {"name": "c", "kind": "Var", "domain": "Int[0..=2]", "init": 0},
                ],
            },
            "contract": {
                "name": "visit_counter_contract",
                "properties": [
                    {"kind": "deadlock_free", "id": "p_dl", "req": ["G1"]},
                    {
                        "kind": "ctl",
                        "id": "p_done",
                        "req": ["G2"],
                        "formula": {"op": "af", "arg": {"op": "atom", "atom": {"kind": "function_completed", "function": "main::w1"}}},
                    },
                ],
            },
        }
        scir_payload = {
            "program": "visit_counter_plan",
            "version": "5.0.0",
            "entry": "main::main",
            "modules": [{
                "name": "main",
                "req": ["G1", "G2"],
                "provides": {"resources": ["m", "c"], "functions": ["main", "w1", "w2"]},
                "requires": {"resources": [], "functions": []},
                "resources": [
                    {"name": "m", "kind": "sync", "type": "Mutex", "mode": "Sync", "req": ["G1"]},
                    {"name": "c", "kind": "var", "type": "Var", "base": {"Int": [0, 2]}, "init": 0, "req": ["G1"]},
                ],
                "protection": [{"var": "c", "lock": "m"}],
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
                            {"id": "b_lock1", "kind": "lock_guard", "resource": "main::m", "req": ["G1"], "body": [
                                {"id": "h_w1", "kind": "seq_hole", "desc": "increment step", "reads": ["c"], "writes": ["c"], "updates_modeled": [{"target": "c", "expr": "c + 1"}], "expected_type": "i64", "req": ["G2"]},
                            ]},
                            {"id": "b_ret1", "kind": "return"},
                        ],
                    },
                    {
                        "name": "w2",
                        "kind": "normal",
                        "form": "closure",
                        "structured_body": [
                            {"id": "b_lock2", "kind": "lock_guard", "resource": "main::m", "req": ["G1"], "body": [
                                {"id": "h_w2", "kind": "seq_hole", "desc": "increment step", "reads": ["c"], "writes": ["c"], "updates_modeled": [{"target": "c", "expr": "c + 1"}], "expected_type": "i64", "req": ["G2"]},
                            ]},
                            {"id": "b_ret2", "kind": "return"},
                        ],
                    },
                ],
            }],
        }
        plan_md = (
            "# Concurrent Visit Counter\n\n"
            "## Summary & Scope\nVerified Mutex counter with two workers.\n\n"
            "## Explicit Engineering Assumptions\n| ID | Assumption |\n| :--- | :--- |\n| A1 | 2 workers |\n\n"
            "## Architecture & Concurrency Flow\n```mermaid\nflowchart LR\n  main --> w1\n```\n\n"
            "## Sequential Implementation Holes\n- `h_w1`: pure step\n\n"
            "## Formal Verification Verdict\n- Status: PASS\n"
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            intent_s = root / "intent.json"
            scir_s = root / "scir.json"
            bp_s = root / "bp.json"
            hole_s = root / "hole.json"
            intent_s.write_text(json.dumps([{"text": json.dumps(intent_payload)}]), encoding="utf-8")
            scir_s.write_text(json.dumps([{"text": json.dumps(scir_payload)}]), encoding="utf-8")
            bp_s.write_text(json.dumps([{"text": plan_md}]), encoding="utf-8")
            hole_s.write_text(
                json.dumps([
                    {
                        "text": json.dumps(
                            {
                                "fn_main_w1": "{ let mut g = shared.r_main__m.lock().unwrap(); g.c += 1; }",
                                "fn_main_w2": "{ let mut g = shared.r_main__m.lock().unwrap(); g.c += 1; }",
                            }
                        )
                    }
                ]),
                encoding="utf-8",
            )

            plan_dir = root / "plan-out"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main([
                    "--binary", str(binary),
                    "--out", str(plan_dir),
                    "plan",
                    "--example", "visit_counter",
                    "--provider", "scripted",
                    "--intent-script", str(intent_s),
                    "--scir-script", str(scir_s),
                    "--blueprint-script", str(bp_s),
                ])
            self.assertEqual(rc, 0, buf.getvalue())
            plan_out = json.loads(buf.getvalue())
            self.assertFalse(plan_out["approved"])
            self.assertTrue((plan_dir / "plan.md").is_file())
            self.assertTrue((plan_dir / "state.json").is_file())
            self.assertTrue((plan_dir / "run_ledger.jsonl").is_file())
            self.assertTrue((plan_dir / "llm_trace" / "trace_summary.json").is_file())

            # Without --approve, build must fail (exit 1).
            buf_unapp = io.StringIO()
            with contextlib.redirect_stdout(buf_unapp):
                rc_unapp = cli_main([
                    "--binary", str(binary),
                    "build",
                    "--plan", str(plan_dir),
                    "--provider", "scripted",
                    "--hole-script", str(hole_s),
                    "--ast-only",
                ])
            self.assertEqual(rc_unapp, 1)

            # With --approve and --ast-only, build verifies cleanly!
            buf_build = io.StringIO()
            report_path = root / "build_report.json"
            with contextlib.redirect_stdout(buf_build):
                rc_build = cli_main([
                    "--binary", str(binary),
                    "--out", str(root / "build-out"),
                    "build",
                    "--plan", str(plan_dir),
                    "--approve",
                    "--provider", "scripted",
                    "--hole-script", str(hole_s),
                    "--ast-only",
                    "--report", str(report_path),
                ])
            self.assertEqual(rc_build, 0, buf_build.getvalue())
            out = json.loads(buf_build.getvalue())
            self.assertEqual(out["status"], "verified")
            self.assertTrue(out["ok"])
            self.assertTrue(report_path.is_file())
            self.assertTrue(Path(out["manifest_path"]).is_file())


if __name__ == "__main__":
    unittest.main()
