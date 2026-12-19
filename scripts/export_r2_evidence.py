#!/usr/bin/env python3
"""Export sanitized R2 review evidence package under docs/review/r2_evidence/."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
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
from concplan.core.toolchain import find_concir_backend, find_spn  # noqa: E402
from concplan.eval.offline_runner import run_offline_control_flow_matrix  # noqa: E402
from concplan.eval.rust_clause_evaluator import evaluate_rust_crate_against_clauses  # noqa: E402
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


def _run_text(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> tuple[int, str, str]:
    proc = subprocess.run(
        argv,
        cwd=str(cwd or ROOT),
        env=env,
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


def _sanitize_text(txt: str) -> str:
    txt = re.sub(r"[A-Za-z]:\\+Users\\+[^\\\s\"']+", "<user_home>", txt)
    txt = re.sub(r"/Users/[^/\s\"']+", "<user_home>", txt)
    txt = re.sub(r"/home/[^/\s\"']+", "<user_home>", txt)
    return txt


def _sanitize_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return _sanitize_text(obj)
    if isinstance(obj, list):
        return [_sanitize_obj(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _sanitize_obj(v) for k, v in obj.items()}
    return obj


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
        "schema": "concir-r2-versions/1",
        "git_repos": git_info,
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
    repos = {
        "parent_r2.diff": ROOT,
        "concir_r2.diff": ROOT / "backends" / "concir",
        "spn_r2.diff": ROOT / "backends" / "spn",
    }
    for fname, rpath in repos.items():
        _, diff_txt, _ = _run_text(["git", "diff", "HEAD"], cwd=rpath)
        (pdir / fname).write_text(_sanitize_text(diff_txt), encoding="utf-8")
    return pdir


def _export_rust_clause_eval_demo(dest: Path, concir_bin: Path, spn_bin: Path | None) -> Path | None:
    if spn_bin is None:
        return None
    spec = {
        "program": "rust_eval",
        "version": "4.0.0",
        "entry": "main::main",
        "modules": [{
            "name": "main",
            "resources": [
                {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
            ],
            "functions": [
                {
                    "name": "main",
                    "kind": "normal",
                    "body": [
                        {"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"},
                        {"sid": "s2", "kind": "join", "handle": "h1"},
                        {"sid": "s3", "kind": "return"},
                    ],
                },
                {
                    "name": "w1",
                    "kind": "normal",
                    "body": [
                        {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                        {"sid": "s2", "kind": "mutex_lock", "resource": "b"},
                        {"sid": "s3", "kind": "mutex_unlock", "resource": "b"},
                        {"sid": "s4", "kind": "mutex_unlock", "resource": "a"},
                        {"sid": "s5", "kind": "return"},
                    ],
                },
            ],
        }],
    }
    contract = {
        "name": "rust_eval_c",
        "properties": [{"id": "dl", "kind": "deadlock_free"}],
        "preserved": [{
            "kind": "reachable",
            "description": "w1 holds a and b simultaneously",
            "goal": {"kind": "holds_all", "function": "main::w1", "resources": ["main::a", "main::b"]},
        }],
    }
    clauses = ["C_deadlock", "C_joint"]
    mapping = {"C_deadlock": ["deadlock_free"], "C_joint": ["w1 holds a and b simultaneously"]}
    results: dict[str, Any] = {}
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        client = ConcirClient(concir_bin, workdir=root / "calls")
        crates = {
            "joint_positive": 'use std::sync::{Arc, Mutex};\nstruct S { a: Mutex<()>, b: Mutex<()> }\nfn w1(s: Arc<S>) { let _a = s.a.lock().unwrap(); let _b = s.b.lock().unwrap(); }\nfn main() { let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) }); let s1 = Arc::clone(&s); std::thread::spawn(move || w1(s1)).join().unwrap(); }\n',
            "early_release_negative": 'use std::sync::{Arc, Mutex};\nstruct S { a: Mutex<()>, b: Mutex<()> }\nfn w1(s: Arc<S>) { { let _a = s.a.lock().unwrap(); } { let _b = s.b.lock().unwrap(); } }\nfn main() { let s = Arc::new(S { a: Mutex::new(()), b: Mutex::new(()) }); let s1 = Arc::clone(&s); std::thread::spawn(move || w1(s1)).join().unwrap(); }\n',
        }
        for label, src in crates.items():
            cdir = root / label
            (cdir / "src").mkdir(parents=True, exist_ok=True)
            (cdir / "Cargo.toml").write_text(f'[package]\nname = "{label}"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
            (cdir / "src" / "main.rs").write_text(src, encoding="utf-8")
            results[label] = {
                "arm_a0": _sanitize_obj(evaluate_rust_crate_against_clauses(crate_dir=cdir, spec_program=spec, frozen_contract=contract, clauses=clauses, clause_to_predicates=mapping, concir_client=client, spn_binary=spn_bin, arm_id="A0_direct_gen", method_accepted=False)),
                "arm_a5": _sanitize_obj(evaluate_rust_crate_against_clauses(crate_dir=cdir, spec_program=spec, frozen_contract=contract, clauses=clauses, clause_to_predicates=mapping, concir_client=client, spn_binary=spn_bin, arm_id="A5_v8_full", method_accepted=True)),
            }
    out = dest / "rust_clause_eval_demo.json"
    out.write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8")
    return out


def _export_probes(dest: Path, probes_script: Path | None) -> Path | None:
    if probes_script is None or not probes_script.is_file():
        return None
    env = dict(os.environ)
    env["PYTHONPATH"] = f"{ROOT / 'src'}{os.pathsep}{ROOT}"
    rc, out_txt, err_txt = _run_text([sys.executable, str(probes_script), "--native"], cwd=ROOT, env=env)
    combined = out_txt + ("\n--- STDERR ---\n" + err_txt if err_txt.strip() else "")
    out = dest / "r2_postfix_probes.txt"
    out.write_text(_sanitize_text(combined), encoding="utf-8")
    expected_post_fix_markers = (
        "edited md hash match False",
        "PlanBundle requires re-verification",
        "missing_initial model pass impl invalid",
        "empty unknown insufficient_evidence",
        "external agent artifact task_id mismatch",
        "requested 0 overall failed dynamic invalid_config",
    )
    if rc != 0 and not all(m in combined for m in expected_post_fix_markers):
        raise RuntimeError(f"Post-fix probes script failed unexpectedly (rc={rc}); see {out}")
    return out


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
        "schema": "concir-r2-hygiene-report/1",
        "files_scanned": scanned,
        "clean": len(findings) == 0,
        "findings": findings,
    }
    (evidence_dir / "hygiene_report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def export_all(out_dir: Path | str, *, probes_script: Path | None = None) -> dict[str, Any]:
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)
    concir_bin = find_concir_backend()
    if concir_bin is None:
        raise FileNotFoundError("concir-backend binary required")
    spn_bin = find_spn()

    with tempfile.TemporaryDirectory() as td:
        client = ConcirClient(concir_bin, workdir=Path(td) / "calls")
        cf_out = run_offline_control_flow_matrix(client=client, out_dir=dest / "offline_control_flow")

    matrix_out = run_offline_matrix_demo(dest / "offline_matrix_demo")
    rust_eval_path = _export_rust_clause_eval_demo(dest, concir_bin, spn_bin)
    probes_path = _export_probes(dest, probes_script)
    versions_path = _export_versions(dest)
    patches_dir = _export_patches(dest)
    hygiene = _run_hygiene_scan(dest)
    return {
        "evidence_dir": str(dest),
        "offline_control_flow_fair": cf_out["fairness"]["comparable"],
        "offline_matrix_demo": matrix_out,
        "rust_clause_eval_demo": str(rust_eval_path) if rust_eval_path else None,
        "probes_output": str(probes_path) if probes_path else None,
        "versions": str(versions_path),
        "patches": str(patches_dir),
        "hygiene_clean": hygiene["clean"],
        "hygiene_findings": hygiene["findings"],
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out-dir", type=Path, default=ROOT / "docs" / "review" / "r2_evidence")
    ap.add_argument("--probes-script", type=Path, default=None)
    args = ap.parse_args()
    default_probes = Path(tempfile.gettempdir()) / "ConcPlanVerify-R2-Probes.py"
    probes = args.probes_script if args.probes_script is not None else (default_probes if default_probes.is_file() else None)
    summary = export_all(args.out_dir, probes_script=probes)
    print(json.dumps(summary, indent=2))
    return 0 if summary["hygiene_clean"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
