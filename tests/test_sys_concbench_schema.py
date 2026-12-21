"""Offline validation tests for the Git-tracked, spec-only Sys-ConcBench suite.

Checks:
1. Strict zero-code gate: only `.json` and `.md` files exist under `benchmarks/sys_concbench/`,
   and no JSON file embeds Rust implementation snippets.
2. Schema conformance for both Draft 2020-12 schemas, all 4 base systems, and all 16 variants.
3. CWE provenance hygiene and complete taxonomy coverage across the 9 target CWEs.
4. Anti-spoiler lint across every model-visible PRD/RFC field and API signature.
5. Exact `concverify` DomainInvariant AST checks (matching `sync_ir::sync::DomainInvariant`)
   plus struct/field cross-referencing against declared `"kind": "state"` structs.
6. Optional live `concverify validate-contract` SSoT check when the Rust binary is available.
7. Cross-industry overlay catalog and README ID completeness.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
BENCH_ROOT = REPO_ROOT / "benchmarks"
SYS_DIR = BENCH_ROOT / "sys_concbench"
SCHEMA_DIR = SYS_DIR / "schema"
BASE_DIR = SYS_DIR / "base_systems"
VARIANTS_DIR = SYS_DIR / "variants"

REQUIRED_CWES = {
    "CWE-833",
    "CWE-367",
    "CWE-362",
    "CWE-667",
    "CWE-821",
    "CWE-190",
    "CWE-682",
    "CWE-665",
    "CWE-662",
}

FORBIDDEN_CODE_SNIPPETS = (
    "fn main(",
    "let mut ",
    "impl ",
    "pub fn ",
    "todo!(",
    "unimplemented!(",
    "use std::sync::",
)

# Case-sensitive substrings forbidden in model-visible PRD/RFC prose and signatures.
BANNED_SPOILER_SUBSTRINGS = (
    "checked_add",
    "checked_sub",
    "checked_mul",
    "saturating_add",
    "saturating_sub",
    "wrapping_add",
    "wrapping_sub",
    "Ordering::",
    "while !",
    "unwrap_or_else",
    "into_inner",
    "compare_exchange",
    "try_lock",
    "notify_one",
    "notify_all",
    "barrier.wait",
    "cvar.wait",
    "std::sync",
    "Mutex",
    "RwLock",
    "Condvar",
    "Barrier::",
    "AtomicU64",
    "AtomicUsize",
    "AtomicBool",
    "thread::spawn",
    "thread::scope",
    "Arc<",
    "ABBA",
    "TOCTOU",
    "CWE-",
    "CVE-",
    "UnwindExit",
    "EarlyReturnErr",
    "DropExit",
    "InitState",
    "lock_order_deadlock",
    "lost_wakeup",
    "spurious_wakeup",
)

# Case-insensitive regexes forbidden in model-visible PRD/RFC prose and signatures.
BANNED_SPOILER_REGEXES = (
    re.compile(r"\bpoison(?:ed|ing)?\b", re.IGNORECASE),
    re.compile(r"\block order(?:ing)?\b", re.IGNORECASE),
    re.compile(r"\block hierarch(?:y|ies)\b", re.IGNORECASE),
    re.compile(r"\bcritical section(?:s)?\b", re.IGNORECASE),
    re.compile(r"\bBarrier\b"),
)

VALID_SCALAR_TYPES = {
    "bool",
    "i8", "i16", "i32", "i64", "i128", "isize",
    "u8", "u16", "u32", "u64", "u128", "usize",
}

VALID_BIN_OPS = {"Add", "Sub", "Mul", "Eq", "Lt", "Le", "Ge", "Gt", "And", "Or"}
VALID_SCOPE_KEYS = {"functions", "locks", "structs"}
ID_RE = re.compile(r"^[0-9]{2}_[a-z0-9_]+$")
CWE_RE = re.compile(r"^CWE-[0-9]+$")


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _iter_model_visible_base_texts(base: dict[str, Any]) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = [
        ("system_overview", base["system_overview"]),
    ]
    for idx, inv in enumerate(base["core_invariants"]):
        items.append((f"core_invariants[{idx}]", inv))
    for mod in base["modules"]:
        mname = mod["name"]
        items.append((f"modules.{mname}.responsibility", mod["responsibility"]))
        for st in mod["structs"]:
            items.append((f"modules.{mname}.structs.{st['name']}.role", st["role"]))
            for field in st["fields"]:
                items.append((f"modules.{mname}.structs.{st['name']}.{field['name']}.type", field["type"]))
        for en in mod["enums"]:
            items.append((f"modules.{mname}.enums.{en['name']}.role", en["role"]))
        for meth in mod["methods"]:
            items.append((f"modules.{mname}.methods.{meth['name']}.role", meth["role"]))
            items.append((f"modules.{mname}.methods.{meth['name']}.returns", meth["returns"]))
            for param in meth["params"]:
                items.append((f"modules.{mname}.methods.{meth['name']}.{param['name']}.type", param["type"]))
    return items


def _iter_model_visible_variant_texts(variant: dict[str, Any]) -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = [
        ("title", variant["title"]),
        ("natural_language_spec", variant["natural_language_spec"]),
    ]
    ext = variant["interface_extensions"]
    for st in ext["structs"]:
        items.append((f"interface_extensions.structs.{st['name']}.role", st["role"]))
        for field in st["fields"]:
            items.append((f"interface_extensions.structs.{st['name']}.{field['name']}.type", field["type"]))
    for en in ext["enums"]:
        items.append((f"interface_extensions.enums.{en['name']}.role", en["role"]))
    for meth in ext["methods"]:
        items.append((f"interface_extensions.methods.{meth['name']}.role", meth["role"]))
        items.append((f"interface_extensions.methods.{meth['name']}.returns", meth["returns"]))
        for param in meth["params"]:
            items.append((f"interface_extensions.methods.{meth['name']}.{param['name']}.type", param["type"]))
    ep = ext["scenario_entrypoint"]
    items.append(("interface_extensions.scenario_entrypoint.returns", ep["returns"]))
    items.append(("interface_extensions.scenario_entrypoint.role", ep["role"]))
    items.append(("interface_extensions.main_obligation", ext["main_obligation"]))

    bo = variant["behavioral_obligations"]
    items.append(("behavioral_obligations.concurrency_profile.workload_summary", bo["concurrency_profile"]["workload_summary"]))
    for idx, crit in enumerate(bo["acceptance_criteria"]):
        items.append((f"behavioral_obligations.acceptance_criteria[{idx}]", crit))
    return items


def _validate_expr(node: Any, vars_out: set[str], ctx: str) -> None:
    if not isinstance(node, dict) or len(node) != 1:
        raise AssertionError(f"{ctx}: Expr must be a single-key object, got {node!r}")
    key, val = next(iter(node.items()))
    if key == "Int":
        if not isinstance(val, int) or isinstance(val, bool):
            raise AssertionError(f"{ctx}: Int must be integer, got {val!r}")
    elif key == "Bool":
        if not isinstance(val, bool):
            raise AssertionError(f"{ctx}: Bool must be bool, got {val!r}")
    elif key in ("Var", "Pre"):
        if not isinstance(val, str) or not val.strip():
            raise AssertionError(f"{ctx}: {key} must be non-empty string, got {val!r}")
        vars_out.add(val)
    elif key == "Not":
        _validate_expr(val, vars_out, f"{ctx}.Not")
    elif key == "Bin":
        if not isinstance(val, list) or len(val) != 3:
            raise AssertionError(f"{ctx}: Bin must be [op, lhs, rhs], got {val!r}")
        op, lhs, rhs = val
        if op not in VALID_BIN_OPS:
            raise AssertionError(f"{ctx}: unsupported Bin op {op!r}")
        _validate_expr(lhs, vars_out, f"{ctx}.Bin({op}).lhs")
        _validate_expr(rhs, vars_out, f"{ctx}.Bin({op}).rhs")
    elif key == "If":
        if not isinstance(val, list) or len(val) != 3:
            raise AssertionError(f"{ctx}: If must be [cond, then, else], got {val!r}")
        for idx, sub in enumerate(val):
            _validate_expr(sub, vars_out, f"{ctx}.If[{idx}]")
    else:
        raise AssertionError(f"{ctx}: unknown Expr variant {key!r}")


def _collect_state_structs(*struct_groups: list[dict[str, Any]]) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    for group in struct_groups:
        for st in group:
            if st["kind"] == "state":
                out[st["name"]] = {f["name"]: f["type"] for f in st["fields"]}
    return out


class SysConcBenchSchemaTests(unittest.TestCase):
    def _load_all(self) -> tuple[dict[str, dict[str, Any]], list[tuple[Path, dict[str, Any]]]]:
        bases: dict[str, dict[str, Any]] = {}
        for bf in sorted(BASE_DIR.glob("*.json")):
            doc = _load_json(bf)
            self.assertEqual(doc["id"], bf.stem, f"filename must match id in {bf.name}")
            bases[doc["id"]] = doc
        variants: list[tuple[Path, dict[str, Any]]] = []
        for vf in sorted(VARIANTS_DIR.glob("*.json")):
            doc = _load_json(vf)
            self.assertEqual(doc["id"], vf.stem, f"filename must match id in {vf.name}")
            variants.append((vf, doc))
        return bases, variants

    def test_zero_code_gate(self) -> None:
        self.assertTrue(SYS_DIR.is_dir(), f"missing {SYS_DIR}")
        files = [p for p in SYS_DIR.rglob("*") if p.is_file()]
        self.assertGreaterEqual(len(files), 24)
        bad_ext = [p for p in files if p.suffix.lower() not in {".json", ".md"}]
        self.assertEqual(bad_ext, [], f"sys_concbench must contain only .json and .md: {bad_ext}")

        for jf in sorted(SYS_DIR.rglob("*.json")):
            raw = jf.read_text(encoding="utf-8")
            for snippet in FORBIDDEN_CODE_SNIPPETS:
                self.assertNotIn(snippet, raw, f"{jf.relative_to(REPO_ROOT)} contains forbidden Rust snippet {snippet!r}")

    def test_schemas_and_base_systems_valid(self) -> None:
        base_schema = _load_json(SCHEMA_DIR / "base_system.schema.json")
        var_schema = _load_json(SCHEMA_DIR / "variant_task.schema.json")
        for s_path, s_doc in (
            ("base_system.schema.json", base_schema),
            ("variant_task.schema.json", var_schema),
        ):
            self.assertEqual(s_doc.get("$schema"), "https://json-schema.org/draft/2020-12/schema", s_path)
            self.assertFalse(s_doc.get("additionalProperties", True), s_path)

        req_base = set(base_schema["required"])
        req_var = set(var_schema["required"])
        bases, variants = self._load_all()

        self.assertEqual(len(bases), 4, "expected exactly 4 base systems")
        self.assertEqual(len(variants), 16, "expected exactly 16 business variants")

        for bid, base in bases.items():
            self.assertEqual(set(base.keys()), req_base, f"key mismatch in base {bid}")
            self.assertEqual(base["schema_version"], "sys-concbench-base/1")
            self.assertRegex(bid, ID_RE)

            loc = base["estimated_loc_range"]
            self.assertEqual(set(loc.keys()), {"min", "max"})
            self.assertGreaterEqual(loc["min"], 250)
            self.assertLessEqual(loc["max"], 650)
            self.assertLessEqual(loc["min"], loc["max"])

            cc = base["crate_constraints"]
            self.assertEqual(cc["edition"], "2024")
            self.assertIs(cc["forbid_unsafe"], True)
            self.assertEqual(cc["external_dependencies"], [])
            self.assertEqual(cc["crate_layout"], "multi_module_binary_crate")
            self.assertEqual(cc["entrypoint"], "src/main.rs")
            self.assertGreaterEqual(len(cc["required_modules"]), 3)
            self.assertLessEqual(len(cc["required_modules"]), 5)

            mod_names = [m["name"] for m in base["modules"]]
            self.assertEqual(mod_names, cc["required_modules"], f"module list mismatch in {bid}")
            for mod in base["modules"]:
                self.assertEqual(mod["path"], f"src/{mod['name']}.rs")
                self.assertGreaterEqual(len(mod["methods"]), 1)

            self.assertGreaterEqual(len(base["system_overview"]), 100)
            self.assertGreaterEqual(len(base["core_invariants"]), 1)

        by_base_indices: dict[str, set[int]] = {bid: set() for bid in bases}
        seen_var_ids: set[str] = set()
        for vf, var in variants:
            self.assertEqual(set(var.keys()), req_var, f"key mismatch in variant {vf.name}")
            self.assertEqual(var["schema_version"], "sys-concbench-variant/1")
            self.assertRegex(var["id"], ID_RE)
            self.assertNotIn(var["id"], seen_var_ids)
            seen_var_ids.add(var["id"])

            bid = var["base_system_id"]
            self.assertIn(bid, bases, f"{vf.name} references unknown base_system_id {bid}")
            self.assertIn(var["variant_index"], (1, 2, 3, 4))
            by_base_indices[bid].add(var["variant_index"])
            self.assertIn(var["difficulty"], ("medium", "hard", "expert"))
            self.assertGreaterEqual(len(var["natural_language_spec"]), 140)

            base_mods = set(bases[bid]["crate_constraints"]["required_modules"])
            self.assertGreaterEqual(len(var["target_modules"]), 2)
            self.assertTrue(set(var["target_modules"]).issubset(base_mods), f"{vf.name} has unknown target_modules")
            ext_mods = var["interface_extensions"]["modules"]
            self.assertTrue(set(ext_mods).issubset(base_mods), f"{vf.name} has unknown extension modules")
            for meth in var["interface_extensions"]["methods"]:
                self.assertIn(meth["module"], base_mods, f"{vf.name} method {meth['name']} uses unknown module")

            bo = var["behavioral_obligations"]
            self.assertGreaterEqual(bo["concurrency_profile"]["min_concurrent_workers"], 2)
            self.assertGreaterEqual(len(bo["acceptance_criteria"]), 3)

            sc = var["structural_constraints"]
            self.assertGreaterEqual(len(sc), 3)
            self.assertTrue(
                any(c["kind"] == "must_contain" and "forbid(unsafe_code)" in c["pattern"] for c in sc),
                f"{vf.name} must enforce #![forbid(unsafe_code)]",
            )
            self.assertTrue(
                any(c["kind"] == "min_module_files" and c.get("min", 0) >= 4 for c in sc),
                f"{vf.name} must enforce >= 4 module files",
            )
            for c in sc:
                self.assertIn(c["kind"], {"must_contain", "must_not_contain", "min_occurrences", "min_module_files"})
                if c["kind"] in {"min_occurrences", "min_module_files"}:
                    self.assertGreaterEqual(c.get("min", 0), 1, f"{vf.name} missing positive min on {c}")

        for bid, idxs in by_base_indices.items():
            self.assertEqual(idxs, {1, 2, 3, 4}, f"base {bid} must have variants 1..4, got {idxs}")

    def test_cwe_provenance_and_taxonomy_coverage(self) -> None:
        _, variants = self._load_all()
        covered: set[str] = set()
        for vf, var in variants:
            prov = var["cwe_provenance"]
            self.assertEqual(
                set(prov.keys()),
                {
                    "evaluator_only",
                    "primary_cwe",
                    "secondary_cwes",
                    "failure_family",
                    "protocol_inspiration",
                    "conceptual_risk",
                },
                vf.name,
            )
            self.assertIs(prov["evaluator_only"], True, f"{vf.name} cwe_provenance must set evaluator_only: true")
            self.assertRegex(prov["primary_cwe"], CWE_RE, vf.name)
            self.assertLessEqual(len(prov["secondary_cwes"]), 2, vf.name)
            self.assertNotIn(prov["primary_cwe"], prov["secondary_cwes"], vf.name)
            covered.add(prov["primary_cwe"])
            for sec in prov["secondary_cwes"]:
                self.assertRegex(sec, CWE_RE, vf.name)
                covered.add(sec)

        missing = REQUIRED_CWES - covered
        self.assertEqual(missing, set(), f"missing required CWE categories across suite: {sorted(missing)}")

    def test_anti_spoiler_lint_on_model_visible_fields(self) -> None:
        bases, variants = self._load_all()
        targets: list[tuple[str, list[tuple[str, str]]]] = []
        for bid, base in bases.items():
            targets.append((f"base_systems/{bid}.json", _iter_model_visible_base_texts(base)))
        for vf, var in variants:
            targets.append((f"variants/{vf.name}", _iter_model_visible_variant_texts(var)))

        violations: list[str] = []
        for src, pairs in targets:
            for field_path, text in pairs:
                for token in BANNED_SPOILER_SUBSTRINGS:
                    if token in text:
                        violations.append(f"{src}:{field_path} leaked banned token {token!r}")
                for rx in BANNED_SPOILER_REGEXES:
                    if rx.search(text):
                        violations.append(f"{src}:{field_path} matched banned pattern /{rx.pattern}/")
        self.assertEqual(violations, [], "Anti-spoiler violations detected:\n" + "\n".join(violations))

    def test_formal_contract_ast_and_state_field_grounding(self) -> None:
        bases, variants = self._load_all()
        global_inv_ids: set[str] = set()

        for vf, var in variants:
            fc = var["formal_contract"]
            self.assertIs(fc["evaluator_only"], True, f"{vf.name} formal_contract must set evaluator_only: true")
            self.assertIsInstance(fc["require_init"], bool)
            self.assertGreaterEqual(len(fc["protocol_obligations"]), 1)

            dc = fc["domain_contract"]
            self.assertIsInstance(dc, dict, f"{vf.name} must define a domain_contract")
            self.assertEqual(set(dc.keys()), {"name", "domain_invariants"}, vf.name)
            invs = dc["domain_invariants"]
            self.assertGreaterEqual(len(invs), 1, vf.name)

            base = bases[var["base_system_id"]]
            base_structs = [st for mod in base["modules"] for st in mod["structs"]]
            ext_structs = var["interface_extensions"]["structs"]
            state_structs = _collect_state_structs(base_structs, ext_structs)

            for inv in invs:
                ctx = f"{vf.name}:{inv.get('id')}"
                inv_id = inv.get("id")
                self.assertTrue(isinstance(inv_id, str) and inv_id.strip(), f"{ctx} missing id")
                self.assertNotIn(inv_id, global_inv_ids, f"duplicate invariant id {inv_id!r}")
                global_inv_ids.add(inv_id)

                scope = inv.get("scope")
                self.assertIsInstance(scope, dict, f"{ctx} missing scope")
                self.assertTrue(set(scope.keys()).issubset(VALID_SCOPE_KEYS), f"{ctx} has unknown scope keys")
                scoped_structs = scope.get("structs") or []
                self.assertGreaterEqual(len(scoped_structs), 1, f"{ctx} must scope to >= 1 state struct")
                allowed_fields: set[str] = set()
                for sname in scoped_structs:
                    self.assertIn(sname, state_structs, f"{ctx} references unknown state struct {sname!r}")
                    for fname, ftype in state_structs[sname].items():
                        self.assertIn(ftype, VALID_SCALAR_TYPES, f"{ctx} field {sname}.{fname} has non-scalar type {ftype!r}")
                        allowed_fields.add(fname)

                kind = inv.get("kind")
                used_vars: set[str] = set()
                if kind == "conservation":
                    self.assertEqual(set(inv.keys()), {"kind", "id", "scope", "expr_lhs", "expr_rhs"}, ctx)
                    self.assertNotEqual(inv["expr_lhs"], inv["expr_rhs"], f"{ctx} is tautological")
                    _validate_expr(inv["expr_lhs"], used_vars, f"{ctx}.expr_lhs")
                    _validate_expr(inv["expr_rhs"], used_vars, f"{ctx}.expr_rhs")
                elif kind == "bounds":
                    self.assertEqual(set(inv.keys()), {"kind", "id", "scope", "expr", "min", "max"}, ctx)
                    _validate_expr(inv["expr"], used_vars, f"{ctx}.expr")
                    _validate_expr(inv["min"], used_vars, f"{ctx}.min")
                    _validate_expr(inv["max"], used_vars, f"{ctx}.max")
                    if "Int" in inv["min"] and "Int" in inv["max"]:
                        self.assertLessEqual(inv["min"]["Int"], inv["max"]["Int"], f"{ctx} min > max")
                elif kind == "monotonic":
                    self.assertEqual(set(inv.keys()), {"kind", "id", "scope", "expr", "strict"}, ctx)
                    self.assertIsInstance(inv["strict"], bool, ctx)
                    _validate_expr(inv["expr"], used_vars, f"{ctx}.expr")
                elif kind == "predicate":
                    allowed_keys = {"kind", "id", "scope", "pre", "post", "check_err_exits"}
                    self.assertTrue({"kind", "id", "scope", "pre", "post"}.issubset(inv.keys()), ctx)
                    self.assertTrue(set(inv.keys()).issubset(allowed_keys), ctx)
                    if inv["pre"] is not None:
                        _validate_expr(inv["pre"], used_vars, f"{ctx}.pre")
                    self.assertNotEqual(inv["post"], {"Bool": True}, f"{ctx} has tautological post")
                    _validate_expr(inv["post"], used_vars, f"{ctx}.post")
                else:
                    self.fail(f"{ctx} has unknown DomainInvariant kind {kind!r}")

                unknown_vars = used_vars - allowed_fields
                self.assertEqual(
                    unknown_vars,
                    set(),
                    f"{ctx} references undeclared field(s) {sorted(unknown_vars)} not on {scoped_structs}",
                )

    def test_formal_contracts_accepted_by_concverify_cli(self) -> None:
        from concplan.core.toolchain import find_concverify

        concverify_bin = find_concverify()
        if concverify_bin is None:
            self.skipTest("concverify binary not installed (set CONCVERIFY_BIN to run live SSoT check)")

        _, variants = self._load_all()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            for vf, var in variants:
                contract_path = tmp_dir / f"{vf.stem}.contract.json"
                contract_path.write_text(json.dumps(var["formal_contract"]["domain_contract"]), encoding="utf-8")
                proc = subprocess.run(
                    [str(concverify_bin), "validate-contract", str(contract_path)],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=15,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, f"{vf.name} validate-contract failed: {proc.stdout}\n{proc.stderr}")
                payload = json.loads(proc.stdout)
                self.assertEqual(payload.get("verdict"), "PASS", f"{vf.name}: {payload}")
                self.assertIs(payload.get("validation", {}).get("ok"), True, f"{vf.name}: {payload}")

    def test_overlays_and_readmes_complete(self) -> None:
        bases, variants = self._load_all()
        overlays_doc = _load_json(SYS_DIR / "domain_transfer_overlays.json")
        self.assertEqual(overlays_doc.get("schema_version"), "sys-concbench-overlays/1")
        by_base = overlays_doc.get("overlays_by_base_system") or {}
        self.assertEqual(set(by_base.keys()), set(bases.keys()))

        seen_overlay_ids: set[str] = set()
        for bid, base in bases.items():
            entries = by_base[bid]
            self.assertGreaterEqual(len(entries), 2, f"{bid} needs >= 2 overlays")
            base_mod_set = set(base["crate_constraints"]["required_modules"])
            for ov in entries:
                self.assertNotIn(ov["overlay_id"], seen_overlay_ids)
                seen_overlay_ids.add(ov["overlay_id"])
                self.assertEqual(set(ov["module_renames"].keys()), base_mod_set, f"{ov['overlay_id']} module_renames mismatch")
                self.assertEqual(len(set(ov["module_renames"].values())), len(base_mod_set), f"{ov['overlay_id']} duplicate rename target")
                self.assertGreaterEqual(len(ov["entity_renames"]), 3)
                self.assertGreaterEqual(len(ov["metric_units"]), 1)

        root_readme = (BENCH_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("nl_concbench", root_readme)
        self.assertIn("sys_concbench", root_readme)

        sys_readme = (SYS_DIR / "README.md").read_text(encoding="utf-8")
        for bid in bases:
            self.assertIn(bid, sys_readme, f"sys_concbench/README.md missing base id {bid}")
        for _, var in variants:
            self.assertIn(var["id"], sys_readme, f"sys_concbench/README.md missing variant id {var['id']}")


if __name__ == "__main__":
    unittest.main()
