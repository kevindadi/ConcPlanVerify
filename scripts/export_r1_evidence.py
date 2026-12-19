#!/usr/bin/env python3
"""Export sanitized R1 review evidence package under docs/review/r1_evidence/ (Section 6)."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from concplan.core.concir_client import ConcirClient  # noqa: E402
from concplan.core.providers import ScriptedProvider  # noqa: E402
from concplan.core.toolchain import find_concir_backend, find_spn  # noqa: E402
from concplan.eval.historical_audit import export_historical_audit_files  # noqa: E402
from concplan.pipeline.e2e import build_approved_plan  # noqa: E402
from concplan.planning import create_plan  # noqa: E402
from scripts.run_offline_matrix_demo import run_offline_matrix_demo  # noqa: E402


_SECRET_AND_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unix_users_path", re.compile(r"/Users/")),
    ("unix_home_path", re.compile(r"/home/")),
    ("win_users_path", re.compile(r"[A-Za-z]:\\+Users\\+")),
    ("sk_api_key", re.compile(r"sk-[A-Za-z0-9]{20,}")),
    ("bearer_token", re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}")),
    ("deepseek_key_assign", re.compile(r"DEEPSEEK_API_KEY\s*=\s*['\"]?[A-Za-z0-9_-]{8,}")),
    ("openai_key_assign", re.compile(r"OPENAI_API_KEY\s*=\s*['\"]?[A-Za-z0-9_-]{8,}")),
)


def _run_text(argv: list[str], *, cwd: Path | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        argv,
        cwd=str(cwd or ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _sha256_file(p: Path | None) -> str | None:
    if p is None or not p.is_file():
        return None
    return hashlib.sha256(p.read_bytes()).hexdigest()


def _export_versions(dest: Path) -> Path:
    repos = {
        "parent": ROOT,
        "backends/concir": ROOT / "backends" / "concir",
        "backends/unipn": ROOT / "backends" / "unipn",
        "backends/spn": ROOT / "backends" / "spn",
    }
    git_info: dict[str, Any] = {}
    for label, path in repos.items():
        _, head, _ = _run_text(["git", "rev-parse", "HEAD"], cwd=path)
        _, st, _ = _run_text(["git", "status", "--short"], cwd=path)
        git_info[label] = {
            "head": head.strip(),
            "dirty_files": [ln for ln in st.splitlines() if ln.strip()],
        }

    _, py_ver, _ = _run_text([sys.executable, "--version"])
    _, stable_rustc, _ = _run_text(["rustc", "+stable", "--version"])
    _, spn_rustc, _ = _run_text(["rustc", "+nightly-2026-11-25", "--version"])
    concir_bin = find_concir_backend()
    spn_bin = find_spn()

    payload = {
        "schema": "concir-r1-versions/1",
        "git_repos": git_info,
        "historical_audit_commit": "0ddc21bba",
        "anonymous_artifact_ref": "origin/artifact-anonymous",
        "toolchains": {
            "python": py_ver.strip(),
            "concir_rustc_stable": stable_rustc.strip(),
            "spn_rustc_nightly": spn_rustc.strip(),
        },
        "binaries": {
            "concir_backend_name": concir_bin.name if concir_bin else None,
            "concir_backend_sha256": _sha256_file(concir_bin),
            "spn_name": spn_bin.name if spn_bin else None,
            "spn_sha256": _sha256_file(spn_bin),
        },
    }
    out = dest / "versions_and_toolchains.json"
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return out


def _export_patches(dest: Path) -> Path:
    pdir = dest / "patches"
    pdir.mkdir(parents=True, exist_ok=True)

    _, main_diff, _ = _run_text(["git", "diff"], cwd=ROOT)
    _, concir_diff, _ = _run_text(["git", "-C", "backends/concir", "diff"], cwd=ROOT)
    _, spn_diff, _ = _run_text(["git", "-C", "backends/spn", "diff"], cwd=ROOT)

    (pdir / "main.diff").write_text(main_diff, encoding="utf-8")
    (pdir / "concir.diff").write_text(concir_diff, encoding="utf-8")
    (pdir / "spn.diff").write_text(spn_diff, encoding="utf-8")

    # Copy submodule new file so independent reviewers can inspect it directly.
    diff_test_src = ROOT / "backends/concir/crates/concir-verify/tests/differential_and_temporal.rs"
    if diff_test_src.is_file():
        (pdir / "concir_differential_and_temporal.rs").write_text(
            diff_test_src.read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    new_files: dict[str, list[str]] = {}
    for label, sub in [("parent", "."), ("backends/concir", "backends/concir"), ("backends/spn", "backends/spn")]:
        _, st, _ = _run_text(["git", "-C", sub, "status", "--porcelain"], cwd=ROOT)
        added = []
        for ln in st.splitlines():
            if ln.startswith("?? "):
                rel = ln[3:].strip()
                if rel.startswith("docs/review/r1_evidence"):
                    continue
                added.append(rel)
        new_files[label] = added

    manifest_path = pdir / "new_files_manifest.json"
    manifest_path.write_text(json.dumps(new_files, indent=2) + "\n", encoding="utf-8")
    return pdir


def _export_replayable_example(dest: Path) -> Path:
    """Export one complete real-backend replayable example (SCIR -> CIR -> counterexample -> repair -> Rust -> MIR refinement)."""
    from tests.test_planning_workflow import _sample_intent_json, _sample_scir, _valid_plan_md

    ex_dir = dest / "replayable_example"
    ex_dir.mkdir(parents=True, exist_ok=True)

    concir_bin = find_concir_backend()
    spn_bin = find_spn()
    if concir_bin is None or spn_bin is None:
        raise FileNotFoundError("Both concir-backend and spn release binaries are required for replayable_example")

    intent_raw = _sample_intent_json(workers=2)
    intent_raw["requirement_mappings"] = [
        {"clause_id": "G1", "contract_property_id": "p_dl", "scir_targets": ["main::w1", "main::w2"]},
        {"clause_id": "G2", "contract_property_id": "p_live", "scir_targets": ["main::w1"]},
    ]
    scir_buggy = _sample_scir(reverse_w2_locks=True)
    plan_md = _valid_plan_md()

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        client = ConcirClient(concir_bin, workdir=root / "calls")

        # 1. Run buggy SCIR through lower + explore to capture real counterexample.
        buggy_scir_path = ex_dir / "scir_buggy.json"
        buggy_scir_path.write_text(json.dumps(scir_buggy, indent=2) + "\n", encoding="utf-8")
        contract_path = ex_dir / "contract.json"
        contract_path.write_text(json.dumps(intent_raw["contract"], indent=2) + "\n", encoding="utf-8")
        low_path = ex_dir / "lowered_cir_buggy.json"
        tm_path = ex_dir / "trace_map_buggy.json"
        low_res = client.lower(buggy_scir_path, out_path=low_path, trace_map_path=tm_path)
        assert low_res.status == "pass", f"lower failed: {low_res}"
        exp_buggy = client.explore(low_path, contract_path)
        (ex_dir / "buggy_explore_report.json").write_text(
            json.dumps(exp_buggy.payload, indent=2) + "\n",
            encoding="utf-8",
        )

        # 2. Run create_plan (which exercises deterministic repair on SCIR!), approve, and build with real SPN+ConcIR.
        bundle = create_plan(
            "G1: No deadlocks across locks. G2: Workers eventually complete. G3: Sequential pure math inside holes.",
            client=client,
            out_dir=root / "plan",
            intent_provider=ScriptedProvider([{"text": json.dumps(intent_raw)}]),
            scir_provider=ScriptedProvider([{"text": json.dumps(scir_buggy)}]),
            repair_provider=ScriptedProvider([{"text": json.dumps(_sample_scir(reverse_w2_locks=False))}]),
            blueprint_provider=ScriptedProvider([{"text": plan_md}]),
            approve=True,
        )
        assert bundle.proof_summary.status == "PASS", bundle.proof_summary
        rep_cir = bundle.effective_cir()
        assert rep_cir is not None
        (ex_dir / "repaired_cir.json").write_text(json.dumps(rep_cir, indent=2) + "\n", encoding="utf-8")
        if bundle.scir is not None:
            (ex_dir / "scir_preserved.json").write_text(json.dumps(bundle.scir, indent=2) + "\n", encoding="utf-8")

        exp_repaired = client.explore(ex_dir / "repaired_cir.json", contract_path)
        (ex_dir / "repaired_explore_report.json").write_text(
            json.dumps(exp_repaired.payload, indent=2) + "\n",
            encoding="utf-8",
        )

        # Export repair diff (from buggy lowered CIR vs repaired CIR).
        repair_diff = {
            "buggy_outcome": (exp_buggy.payload or {}).get("outcome"),
            "repaired_outcome": (exp_repaired.payload or {}).get("outcome"),
            "por_requested": (exp_repaired.payload or {}).get("por_requested"),
            "por_effective": (exp_repaired.payload or {}).get("por_effective"),
            "por_disabled_reason": (exp_repaired.payload or {}).get("por_disabled_reason"),
            "deterministic_repair_applied": bundle.repaired_cir is not None,
            "plan_schema_version": bundle.plan_schema_version,
            "plan_hash": bundle.plan_hash,
        }
        (ex_dir / "repair_diff.json").write_text(json.dumps(repair_diff, indent=2) + "\n", encoding="utf-8")

        # Build Rust crate & run real SPN + ConcIR MIR refinement.
        build_res = build_approved_plan(
            bundle,
            client=client,
            out_dir=root / "build",
            approve=True,
            hole_provider=ScriptedProvider([{"text": json.dumps({"h_w1": "10 + 2", "h_w2": "20 + 1"})}]),
            codegen_mode="mechanical",
            run_dynamic_conform=True,
            native_runs=2,
            taskwise=False,
        )
        assert build_res.status == "verified", f"replay build failed: {build_res.error} / {build_res.static_report}"
        filled_main = Path(build_res.filled_dir) / "src" / "main.rs"
        if filled_main.is_file():
            (ex_dir / "rust_skeleton_excerpt.rs").write_text(
                filled_main.read_text(encoding="utf-8"),
                encoding="utf-8",
            )
        def _sanitize_temp_paths(obj: Any) -> Any:
            root_s = str(root)
            root_posix = root.as_posix()
            if isinstance(obj, str):
                return obj.replace(root_s, "<replay-temp>").replace(root_posix, "<replay-temp>")
            if isinstance(obj, list):
                return [_sanitize_temp_paths(x) for x in obj]
            if isinstance(obj, dict):
                return {k: _sanitize_temp_paths(v) for k, v in obj.items()}
            return obj

        (ex_dir / "refinement_report.json").write_text(
            json.dumps(_sanitize_temp_paths(build_res.static_report), indent=2) + "\n",
            encoding="utf-8",
        )

        trace_map_summary = {
            "program": intent_raw["contract"]["name"],
            "final_build_status": build_res.status,
            "verification_scope": build_res.verification_scope,
            "dynamic_conformance_status": build_res.dynamic_conformance_status,
            "clauses": (build_res.manifest or {}).get("clauses", []),
            "links": (build_res.manifest or {}).get("links", []),
            "spn_check_statuses": (
                (build_res.static_report or {}).get("metadata", {}).get("check_statuses")
            ),
        }
        (ex_dir / "traceability_map.json").write_text(
            json.dumps(trace_map_summary, indent=2) + "\n",
            encoding="utf-8",
        )
    return ex_dir


def _run_hygiene_scan(evidence_dir: Path) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    scanned = 0
    for path in sorted(evidence_dir.rglob("*")):
        if not path.is_file():
            continue
        if path.name in ("hygiene_report.json", "versions_and_toolchains.json") or path.parent.name == "patches":
            continue
        if path.suffix.lower() not in (".json", ".csv", ".md", ".rs", ".txt"):
            continue
        scanned += 1
        txt = path.read_text(encoding="utf-8", errors="replace")
        for label, pat in _SECRET_AND_PATH_PATTERNS:
            if pat.search(txt):
                findings.append({"file": path.relative_to(evidence_dir).as_posix(), "pattern": label})

    report = {
        "schema": "concir-r1-hygiene-report/1",
        "files_scanned": scanned,
        "clean": len(findings) == 0,
        "findings": findings,
    }
    (evidence_dir / "hygiene_report.json").write_text(
        json.dumps(report, indent=2) + "\n",
        encoding="utf-8",
    )
    return report


def export_all(out_dir: Path | str) -> dict[str, Any]:
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    audit_paths = export_historical_audit_files(dest, repo_root=ROOT)
    matrix_out = run_offline_matrix_demo(dest / "offline_matrix_demo")
    replay_dir = _export_replayable_example(dest)
    versions_path = _export_versions(dest)
    patches_dir = _export_patches(dest)
    hygiene = _run_hygiene_scan(dest)
    return {
        "evidence_dir": str(dest),
        "historical_audit_json": str(audit_paths["json"]),
        "historical_audit_csv": str(audit_paths["csv"]),
        "offline_matrix_demo": matrix_out,
        "replayable_example": str(replay_dir),
        "versions": str(versions_path),
        "patches": str(patches_dir),
        "hygiene_clean": hygiene["clean"],
        "hygiene_findings": hygiene["findings"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--out-dir",
        type=Path,
        default=ROOT / "docs" / "review" / "r1_evidence",
    )
    args = ap.parse_args()
    summary = export_all(args.out_dir)
    print(json.dumps(summary, indent=2))
    return 0 if summary["hygiene_clean"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
