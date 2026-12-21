"""Offline validation tests for the Git-tracked, spec-only NL-ConcBench suite.

Ensures `benchmarks/nl_concbench/` stays strictly specification-only (zero Rust
implementation files or solution code), covers >= 12 distinct concurrency patterns,
conforms to `spec_schema.json`, and supplies valid `concverify` domain contracts.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_DIR = REPO_ROOT / "benchmarks" / "nl_concbench"
SPECS_DIR = BENCH_DIR / "specs"


class NLConcBenchSchemaTests(unittest.TestCase):
    def test_no_rust_or_code_artifacts_under_benchmarks(self) -> None:
        self.assertTrue(BENCH_DIR.is_dir(), f"missing {BENCH_DIR}")
        forbidden = [
            p
            for p in BENCH_DIR.rglob("*")
            if p.is_file() and p.suffix.lower() in {".rs", ".toml", ".py", ".sh", ".ps1"}
        ]
        self.assertEqual(forbidden, [], f"benchmarks/ must be spec-only (zero code files): {forbidden}")

    def test_at_least_12_unique_patterns_and_valid_schema(self) -> None:
        spec_files = sorted(SPECS_DIR.glob("*.json"))
        self.assertGreaterEqual(len(spec_files), 12, "NL-ConcBench must include >= 12 concurrency tasks")

        schema = json.loads((BENCH_DIR / "spec_schema.json").read_text(encoding="utf-8"))
        required_top = set(schema["required"])

        seen_ids: set[str] = set()
        seen_patterns: set[str] = set()
        id_re = re.compile(r"^[0-9]{2}_[a-z0-9_]+$")

        for sf in spec_files:
            raw = sf.read_text(encoding="utf-8")
            # Guard against accidentally embedding implementation snippets in spec JSON
            self.assertNotIn("todo!(", raw, f"{sf.name} must not contain Rust implementation macros")
            self.assertNotIn("let mut ", raw, f"{sf.name} must not embed Rust code bodies")

            spec = json.loads(raw)
            self.assertEqual(set(spec.keys()), required_top, f"key mismatch in {sf.name}")
            self.assertEqual(spec["schema_version"], "nl-concbench/1")
            self.assertRegex(spec["id"], id_re)
            self.assertEqual(spec["id"], sf.stem, f"filename must match spec id in {sf.name}")
            self.assertNotIn(spec["id"], seen_ids)
            self.assertNotIn(spec["pattern"], seen_patterns)
            seen_ids.add(spec["id"])
            seen_patterns.add(spec["pattern"])

            self.assertIn(spec["difficulty"], ("easy", "medium", "hard"))
            self.assertGreaterEqual(len(spec["primitives"]), 1)
            self.assertGreaterEqual(len(spec["natural_language_spec"]), 80)

            cc = spec["crate_constraints"]
            self.assertTrue(cc["forbid_unsafe"])
            self.assertEqual(cc["external_dependencies"], [])
            self.assertEqual(cc["crate_layout"], "single_binary_src_main_rs")

            ic = spec["interface_contract"]
            self.assertGreaterEqual(len(ic["functions"]), 1)
            self.assertTrue(ic["main_obligation"])

            fc = spec["formal_contract"]
            self.assertIsInstance(fc["require_init"], bool)
            self.assertGreaterEqual(len(fc["protocol_obligations"]), 1)
            dc = fc["domain_contract"]
            if dc is not None:
                self.assertIn("name", dc)
                invs = dc.get("domain_invariants") or []
                self.assertGreaterEqual(len(invs), 1)
                for inv in invs:
                    self.assertIn(inv.get("kind"), ("conservation", "bounds", "monotonic", "predicate"))
                    self.assertTrue(inv.get("id"))

            bc = spec["behavioral_constraints"]
            self.assertTrue(bc["oracle_kind"])
            self.assertGreaterEqual(len(bc["properties"]), 1)

            sc = spec["structural_constraints"]
            self.assertGreaterEqual(len(sc), 1)
            self.assertTrue(
                any(c.get("kind") == "must_contain" and "forbid(unsafe_code)" in c.get("pattern", "") for c in sc),
                f"{sf.name} must enforce #![forbid(unsafe_code)] structurally",
            )

    def test_domain_skins_catalog_is_valid_and_code_free(self) -> None:
        skins_doc = json.loads((BENCH_DIR / "domain_skins.json").read_text(encoding="utf-8"))
        self.assertEqual(skins_doc.get("schema_version"), "nl-concbench-skins/1")
        skins = skins_doc.get("skins") or []
        self.assertGreaterEqual(len(skins), 6)
        required_fields = {
            "theme_id", "domain_story", "struct_noun", "bucket_a", "bucket_b",
            "capacity_noun", "epoch_noun", "unit_noun", "shard_x", "shard_y", "shard_z",
        }
        seen: set[str] = set()
        for sk in skins:
            self.assertTrue(required_fields.issubset(sk.keys()))
            self.assertNotIn(sk["theme_id"], seen)
            seen.add(sk["theme_id"])


if __name__ == "__main__":
    unittest.main()
