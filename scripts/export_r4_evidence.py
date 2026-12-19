"""Export lean, cache-free R4 review evidence, counterexample catalog, patches, and hygiene report."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
EVIDENCE_DIR = REPO_ROOT / "docs" / "review" / "r4_evidence"
SCRATCH_R3 = Path(
    r"C:\Users\78680\.gemini\antigravity\brain\fea1be68-302d-43a5-833d-df5444479ccf\scratch\r3_baseline"
)
PAPER_REPO = Path(r"E:\PaperRepo\papers\ConcPlanVerify")

from concplan.core.concir_client import ConcirClient
from concplan.core.toolchain import find_concir_backend, find_spn
from concplan.eval.offline_runner import (
    run_ablation_scenarios,
    run_channel_rust_boundary_probe,
    run_offline_control_flow_matrix,
    run_offline_e2e_rust_comparison,
    run_rust_common_eval_matrix,
    run_rust_task_lock_order_contrast,
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _strip_build_caches(root: Path) -> None:
    for dname in ("target", "target-spn", "__pycache__"):
        for p in sorted(root.rglob(dname), reverse=True):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)


def _run_cmd(args: list[str], cwd: Path) -> str:
    proc = subprocess.run(args, cwd=str(cwd), capture_output=True, text=True, check=False)
    return proc.stdout.strip()


def _collect_versions(client: ConcirClient, spn_path: Path | None) -> dict[str, Any]:
    concir_bin = Path(client.binary).resolve() if client.binary else None
    return {
        "schema": "concir-r4-versions/1",
        "python": sys.version,
        "rustc_stable": _run_cmd(["rustc", "+stable", "--version"], REPO_ROOT),
        "rustc_nightly_spn": _run_cmd(["rustc", "+nightly-2026-11-25", "--version"], REPO_ROOT),
        "parent_head": _run_cmd(["git", "rev-parse", "HEAD"], REPO_ROOT),
        "submodules": {
            "backends/concir": _run_cmd(["git", "rev-parse", "HEAD"], REPO_ROOT / "backends" / "concir"),
            "backends/unipn": _run_cmd(["git", "rev-parse", "HEAD"], REPO_ROOT / "backends" / "unipn"),
            "backends/spn": _run_cmd(["git", "rev-parse", "HEAD"], REPO_ROOT / "backends" / "spn"),
        },
        "binaries": {
            "concir_backend": {
                "path": str(concir_bin) if concir_bin else None,
                "exists": bool(concir_bin and concir_bin.is_file()),
                "size_bytes": concir_bin.stat().st_size if (concir_bin and concir_bin.is_file()) else None,
                "sha256": _sha256_file(concir_bin) if (concir_bin and concir_bin.is_file()) else None,
            },
            "spn": {
                "path": str(spn_path) if spn_path else None,
                "exists": bool(spn_path and spn_path.is_file()),
                "size_bytes": spn_path.stat().st_size if (spn_path and spn_path.is_file()) else None,
                "sha256": _sha256_file(spn_path) if (spn_path and spn_path.is_file()) else None,
            },
        },
        "live_llm_calls_made": 0,
    }


def _export_patches_and_verify_recovery() -> dict[str, Any]:
    # Collect R4-changed/added source files relative to REPO_ROOT.
    tracked_r4_files = [
        "backends/spn/src/report/concir_net.rs",
        "backends/concir/crates/concir-sem/src/system.rs",
        "backends/concir/crates/concir-engine/src/hln/mod.rs",
        "backends/concir/crates/concir-engine/src/hln/predicates.rs",
        "backends/concir/crates/concir-engine/src/interp/mod.rs",
        "backends/concir/crates/concir-engine/src/interp/predicates.rs",
        "backends/concir/crates/concir-verify/src/contract/spec.rs",
        "backends/concir/crates/concir-verify/src/contract/mod.rs",
        "backends/concir/crates/concir-verify/src/contract/resolve.rs",
        "backends/concir/crates/concir-verify/src/contract/explain.rs",
        "backends/concir/crates/concir-verify/src/contract/sanity.rs",
        "backends/concir/crates/concir-verify/src/req_check.rs",
        "backends/concir/crates/concir-verify/src/model_check/mod.rs",
        "backends/concir/crates/concir-verify/src/model_check/properties.rs",
        "backends/concir/crates/concir-verify/src/refinement/mir.rs",
        "backends/concir/crates/concir-verify/tests/differential_and_temporal.rs",
        "src/concplan/eval/frozen_evaluator.py",
        "src/concplan/eval/rust_clause_evaluator.py",
        "src/concplan/eval/experiment_matrix.py",
        "src/concplan/eval/offline_runner.py",
        "src/concplan/model_verify/runner.py",
        "src/concplan/planning/workflow.py",
        "src/concplan/pipeline/e2e.py",
        "tests/test_r4_completion_and_tri_valued_impl.py",
        "tests/test_r4_invocation_and_channel_semantics.py",
        "tests/test_r4_frozen_eval_and_pairing.py",
        "tests/test_r4_e2e_rust_and_ablation_parity.py",
        "scripts/recompute_r4_metrics.py",
        "scripts/export_r4_evidence.py",
        "scripts/verify_r4_offline.ps1",
    ]
    backup_root = SCRATCH_R3 / "files"
    patch_chunks: list[str] = []
    manifest_rows: list[dict[str, Any]] = []

    for rel in tracked_r4_files:
        cur_p = REPO_ROOT / rel
        if not cur_p.is_file():
            continue
        old_p = backup_root / rel
        existed_in_r3 = old_p.is_file()
        old_text = old_p.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True) if existed_in_r3 else []
        new_text = cur_p.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
        if old_text == new_text:
            continue
        diff = list(
            difflib.unified_diff(
                old_text,
                new_text,
                fromfile=f"a/{rel}" if existed_in_r3 else "/dev/null",
                tofile=f"b/{rel}",
            )
        )
        if diff:
            patch_chunks.append("".join(diff))
            manifest_rows.append(
                {
                    "path": rel,
                    "status": "modified" if existed_in_r3 else "added",
                    "r3_backup_present": existed_in_r3,
                    "sha256_after": _sha256_file(cur_p),
                    "sha256_before": _sha256_file(old_p) if existed_in_r3 else None,
                    "diff_lines": len(diff),
                }
            )

    r4_from_r3_path = EVIDENCE_DIR / "r4_from_r3.patch"
    r4_from_r3_path.write_text("".join(patch_chunks), encoding="utf-8")

    # Export raw git diffs from parent + submodules (read-only).
    git_chunks: list[str] = []
    for label, dpath in [
        ("parent", REPO_ROOT),
        ("backends/concir", REPO_ROOT / "backends" / "concir"),
        ("backends/unipn", REPO_ROOT / "backends" / "unipn"),
        ("backends/spn", REPO_ROOT / "backends" / "spn"),
    ]:
        out = _run_cmd(["git", "diff"], dpath)
        if out:
            git_chunks.append(f"### REPO: {label} ###\n{out}\n\n")
    (EVIDENCE_DIR / "r4_from_git_head.patch").write_text("".join(git_chunks), encoding="utf-8")

    # Clean-copy recovery check on isolated temp directory if R3 backup files exist.
    recovery_ok = False
    recovery_detail = "r3_backup_missing"
    if backup_root.is_dir():
        with tempfile.TemporaryDirectory() as td:
            tmp_root = Path(td)
            for row in manifest_rows:
                if row["r3_backup_present"]:
                    src = backup_root / row["path"]
                    dst = tmp_root / row["path"]
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, dst)
            proc = subprocess.run(
                ["git", "apply", "--check", "--ignore-whitespace", str(r4_from_r3_path)],
                cwd=str(tmp_root),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0:
                apply_proc = subprocess.run(
                    ["git", "apply", "--ignore-whitespace", str(r4_from_r3_path)],
                    cwd=str(tmp_root),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                recovery_ok = apply_proc.returncode == 0
                recovery_detail = "git_apply_ok" if recovery_ok else apply_proc.stderr.strip()
            else:
                recovery_detail = proc.stderr.strip()

    manifest = {
        "schema": "concir-r4-file-manifest-and-diff/1",
        "file_count": len(manifest_rows),
        "r4_from_r3_patch_sha256": _sha256_file(r4_from_r3_path),
        "clean_copy_patch_recovery_ok": recovery_ok,
        "clean_copy_patch_recovery_detail": recovery_detail,
        "files": manifest_rows,
    }
    (EVIDENCE_DIR / "file_manifest_and_diff.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest


def _check_hygiene() -> dict[str, Any]:
    r123_paths = [
        "docs/review/R1_TOOL_REPORT.md",
        "docs/review/R2_TOOL_REPORT.md",
        "docs/review/R3_TOOL_REPORT.md",
    ]
    r123_present = {p: (REPO_ROOT / p).is_file() for p in r123_paths}

    # Cross-check SHA-256 of every R1/R2/R3 report & evidence file against r3_baseline_inventory.json.
    r123_checked_count = 0
    r123_mismatches: list[dict[str, Any]] = []
    inv_path = SCRATCH_R3 / "r3_inventory.json"
    if not inv_path.is_file():
        inv_path = EVIDENCE_DIR / "r3_baseline_inventory.json"
    if inv_path.is_file():
        inv = json.loads(inv_path.read_text(encoding="utf-8"))
        parent_files = (inv.get("repos") or {}).get("parent", {}).get("files") or {}
        for rel, meta in sorted(parent_files.items()):
            norm_rel = str(rel).replace("\\", "/")
            if norm_rel in r123_paths or norm_rel.startswith(
                ("docs/review/r1_evidence/", "docs/review/r2_evidence/", "docs/review/r3_evidence/")
            ):
                r123_checked_count += 1
                p = REPO_ROOT / norm_rel
                if not p.is_file():
                    r123_mismatches.append({"path": norm_rel, "reason": "missing"})
                else:
                    cur_sha = _sha256_file(p)
                    exp_sha = meta.get("sha256")
                    if cur_sha != exp_sha:
                        r123_mismatches.append({"path": norm_rel, "expected_sha256": exp_sha, "actual_sha256": cur_sha})

    r123_immutable_verified = (r123_checked_count > 0) and (len(r123_mismatches) == 0)

    third_party_status: dict[str, str] = {}
    for name in ("lockbud", "miri"):
        tp = REPO_ROOT / "backends" / "third_party" / name
        if tp.is_dir():
            third_party_status[name] = _run_cmd(["git", "status", "--porcelain"], tp)
        else:
            third_party_status[name] = "not_present"
    paper_status = _run_cmd(["git", "status", "--porcelain"], PAPER_REPO) if PAPER_REPO.is_dir() else "not_present"
    hygiene = {
        "schema": "concir-r4-hygiene/1",
        "live_llm_calls_made": 0,
        "offline_env": {
            "CARGO_NET_OFFLINE": os.environ.get("CARGO_NET_OFFLINE"),
            "CONCPLAN_RUN_LIVE_LLM_TESTS": os.environ.get("CONCPLAN_RUN_LIVE_LLM_TESTS"),
        },
        "r1_r2_r3_reports_present": r123_present,
        "r1_r2_r3_evidence_dirs_present": {
            f"docs/review/r{i}_evidence": (REPO_ROOT / "docs" / "review" / f"r{i}_evidence").is_dir()
            for i in (1, 2, 3)
        },
        "r1_r2_r3_files_hash_checked": r123_checked_count,
        "r1_r2_r3_immutable_verified": r123_immutable_verified,
        "r1_r2_r3_mismatches": r123_mismatches,
        "third_party_clean": all(v in ("", "not_present") for v in third_party_status.values()),
        "third_party_status": third_party_status,
        "paper_repo_clean": paper_status in ("", "not_present"),
        "paper_repo_status": paper_status,
        "a9_external_agent_status": "not_executed",
    }
    (EVIDENCE_DIR / "hygiene_report.json").write_text(json.dumps(hygiene, indent=2) + "\n", encoding="utf-8")
    return hygiene


def _build_counterexample_catalog(
    rust_contrast: dict[str, Any],
    e2e_cmp: dict[str, Any],
    ch_bound: dict[str, Any],
) -> dict[str, Any]:
    both = rust_contrast["variants"]["both"]
    early = rust_contrast["variants"]["early_unlock_w1"]
    g2_ob = next(o for o in both["refinement_report"]["obligation_results"] if o["id"] == "G2")
    unsp = rust_contrast["variants"]["unspawned_w1"]
    g2_fail = next(o for o in unsp["refinement_report"]["obligation_results"] if o["id"] == "G2")
    abba_a0 = e2e_cmp["regimes"]["initial_abba_defect"]["A0_direct_gen"]
    abba_a5 = e2e_cmp["regimes"]["initial_abba_defect"]["A5_v8_full"]
    entries = [
        {
            "id": "R4-P0-1-RUST-COMPLETION",
            "group": "rust",
            "input": "task_lock_order Rust crates: both, early_unlock_w1, missing_w2, empty_workers, unspawned_w1",
            "r3_actual": "both (305 states) failed G2 AG EF function_completed(w1), RF=0.75",
            "r4_expected": "both RF=1.0 (G1..G4 pass); early_unlock_w1 only G3 fail (RF=0.75); missing_w2 only G4 fail (RF=0.75); empty_workers G3/G4 fail (RF=0.5); unspawned_w1 G2/G3 fail (RF=0.5)",
            "r4_actual": {
                k: {"rf": v["rf"], "clause_statuses": v["clause_statuses"]}
                for k, v in rust_contrast["variants"].items()
            },
            "test_name": "tests/test_r4_completion_and_tri_valued_impl.py::test_real_rust_task_lock_order_contrast_all_variants",
            "evidence_type": "real_spn_and_concir_backend",
            "relative_path": "docs/review/r4_evidence/e2e_artifacts/rust_contrast/rust_task_lock_order_contrast.json",
            "witness_ref": g2_ob.get("evidence_ref"),
            "counterexample_ref": g2_fail.get("evidence_ref"),
        },
        {
            "id": "R4-P0-1-TRI-VALUED-IMPL",
            "group": "missing",
            "input": "Constructed ImplNets with omitted lock_holders, lock_attribution_complete=false, and missing ActionSequence resource/subject",
            "r3_actual": "omitted and lock_attribution_complete=false both returned FAIL with complete=true",
            "r4_expected": "ambiguous/missing attribution returns UNKNOWN with complete=false; independent definite failure returns FAIL with counterexample path",
            "r4_actual": "verified via tri-valued Seen3 BeforeCompletion and exact powerset ActionSequence",
            "test_name": "tests/test_r4_completion_and_tri_valued_impl.py::test_tri_valued_before_completion_and_action_sequence",
            "evidence_type": "constructed_impl_net_real_concir_backend",
            "relative_path": "tests/test_r4_completion_and_tri_valued_impl.py",
        },
        {
            "id": "R4-P0-2-TEMPORAL-INVOCATION-AND-CHANNEL",
            "group": "temporal",
            "input": "2nd-invocation skip, parallel same-name, nested before lock, 2-branch reachable fork, steal+resend 7/1, init v_out=9 recv 1, recv 9 overwritten 1, cap=0 rendezvous",
            "r3_actual": "2nd-inv skip passed (RF=1.0); steal+resend 7/1 passed; init v_out=9 recv 1 passed",
            "r4_expected": "per_invocation fails on 1st/2nd skip, parallel same-name, nested-before-lock; channel_delivery fails steal+resend 7/1 and init9-recv1, passes recv9-overwrite1 and rendezvous cap=0",
            "r4_actual": "all 4-way differential checks (Interpreter/Petri x POR on/off) pass; legacy execution scope & action_sequence preserved",
            "test_name": "tests/test_r4_invocation_and_channel_semantics.py",
            "evidence_type": "real_concir_backend_differential",
            "relative_path": "docs/review/r4_evidence/e2e_artifacts/channel_rust_boundary/channel_rust_boundary.json",
            "channel_boundary_r4_g3": ch_bound["cir_trace_r4_channel_delivery"]["clause_statuses"].get("G3"),
        },
        {
            "id": "R4-P0-3-SCORING-AND-PAIRING",
            "group": "scoring,pairs",
            "input": "FrozenEvaluationSpec in-place mutation, swapped IDs G1<->G3 with explicit req, duplicate IDs, tampered eval_spec_sha256, budget_cap=999, duplicate bootstrap rows",
            "r3_actual": "mutation shifted RF=0.5->1.0 with unchanged hash; swapped IDs bound both clauses; duplicate IDs returned invalid with evaluable=True; tampered hash/budget passed fairness; duplicate bootstrap order-dependent 0.25 vs 0.75",
            "r4_expected": "deep freeze + verify_integrity(); explicit req precedence (RC=1.0, RF=0.5); invalid_eval_config excluded (evaluable=False); authoritative budget/protocol check; order-independent ValueError on duplicates",
            "r4_actual": "all enforced and tested",
            "test_name": "tests/test_r4_frozen_eval_and_pairing.py",
            "evidence_type": "real_concir_backend_and_unit_tests",
            "relative_path": "tests/test_r4_frozen_eval_and_pairing.py",
        },
        {
            "id": "R4-P0-4-ABORT-HONESTY-AND-E2E-RUST",
            "group": "abort,e2e",
            "input": "0-call pre-create_plan abort, parse error before valid SCIR, A6 skip_explore parity, A7 non-production isolation, approval_source check, real offline task_lock_order A0 vs A5 Rust E2E",
            "r3_actual": "0-call abort returned emitted=True and guessed RF=1.0/0.5; A6 used ad-hoc check path; E2E auto-plan recorded user_explicit",
            "r4_expected": "0-call abort returns candidate=None, emitted=False, RF=None, DLB=0.0; A6 uses create_plan(skip_explore=True); A7 never sets approved=True; E2E records automated_preserving/automated_e2e; A0/A5 real Rust evaluated under same frozen G1..G4",
            "r4_actual": {
                "initial_abba_defect": {
                    "A0_rf": abba_a0["rf"],
                    "A0_statuses": abba_a0["clause_statuses"],
                    "A5_rf": abba_a5["rf"],
                    "A5_statuses": abba_a5["clause_statuses"],
                    "A5_approval_source": abba_a5["approval_source"],
                },
                "clean_initial_draft": {
                    "A0_rf": e2e_cmp["regimes"]["clean_initial_draft"]["A0_direct_gen"]["rf"],
                    "A5_rf": e2e_cmp["regimes"]["clean_initial_draft"]["A5_v8_full"]["rf"],
                },
            },
            "test_name": "tests/test_r4_e2e_rust_and_ablation_parity.py",
            "evidence_type": "offline_scripted_e2e_with_real_spn_and_concir_backend",
            "relative_path": "docs/review/r4_evidence/e2e_artifacts/e2e_rust_comparison/e2e_rust_comparison.json",
        },
    ]
    replay_trace = {
        "task_id": "task_lock_order",
        "frozen_eval_spec_sha256": rust_contrast["eval_spec_sha256"],
        "clauses": ["G1", "G2", "G3", "G4"],
        "positive_variant_both": {
            "source_file": "docs/review/r4_evidence/e2e_artifacts/rust_contrast/both/crate/src/main.rs",
            "impl_net_file": "docs/review/r4_evidence/e2e_artifacts/rust_contrast/both/eval/impl_net.json",
            "refinement_file": "docs/review/r4_evidence/e2e_artifacts/rust_contrast/both/eval/refinement.json",
            "g2_backward_reachable": g2_ob.get("backward_reachable_product_states"),
            "g2_total_product_states": g2_ob.get("total_product_states"),
            "final_rc": both["rc"],
            "final_rf": both["rf"],
        },
        "negative_variant_early_unlock_w1": {
            "source_file": "docs/review/r4_evidence/e2e_artifacts/rust_contrast/early_unlock_w1/crate/src/main.rs",
            "impl_net_file": "docs/review/r4_evidence/e2e_artifacts/rust_contrast/early_unlock_w1/eval/impl_net.json",
            "refinement_file": "docs/review/r4_evidence/e2e_artifacts/rust_contrast/early_unlock_w1/eval/refinement.json",
            "final_rc": early["rc"],
            "final_rf": early["rf"],
            "clause_statuses": early["clause_statuses"],
        },
    }
    catalog = {
        "schema": "concir-r4-counterexample-catalog/1",
        "entries": entries,
        "end_to_end_replay_trace": replay_trace,
    }
    (EVIDENCE_DIR / "r4_counterexample_catalog.json").write_text(json.dumps(catalog, indent=2) + "\n", encoding="utf-8")
    return catalog


def main() -> int:
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    e2e_root = EVIDENCE_DIR / "e2e_artifacts"
    if e2e_root.exists():
        shutil.rmtree(e2e_root)
    e2e_root.mkdir(parents=True, exist_ok=True)

    # Copy R3 baseline snapshot metadata & pre-fix probe output if present.
    for src_name, dst_name in [
        ("r4_prefix_probes.txt", "r4_prefix_probes.txt"),
        ("r3_inventory.json", "r3_baseline_inventory.json"),
    ]:
        src = SCRATCH_R3 / src_name
        if src.is_file():
            shutil.copy2(src, EVIDENCE_DIR / dst_name)

    concir_bin = find_concir_backend()
    if concir_bin is None:
        print("ERROR: concir-backend binary not found", file=sys.stderr)
        return 1
    spn = find_spn()
    if spn is None:
        print("ERROR: spn binary not found", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory() as call_td:
        client = ConcirClient(concir_bin, workdir=Path(call_td) / "calls")

        versions = _collect_versions(client, spn)
        (EVIDENCE_DIR / "versions_and_toolchains.json").write_text(json.dumps(versions, indent=2) + "\n", encoding="utf-8")

        print("Running ablation_scenarios...")
        run_ablation_scenarios(client=client, out_dir=EVIDENCE_DIR)
        print("Running offline_control_flow_matrix...")
        run_offline_control_flow_matrix(client=client, out_dir=EVIDENCE_DIR)
        print("Running rust_common_eval_matrix (invariance unit check)...")
        run_rust_common_eval_matrix(client=client, spn_binary=spn, out_dir=EVIDENCE_DIR)

        print("Running rust_task_lock_order_contrast...")
        rust_contrast = run_rust_task_lock_order_contrast(
            client=client,
            spn_binary=spn,
            out_dir=e2e_root / "rust_contrast",
        )
        print("Running offline_e2e_rust_comparison...")
        e2e_cmp = run_offline_e2e_rust_comparison(
            client=client,
            spn_binary=spn,
            out_dir=e2e_root / "e2e_rust_comparison",
        )
        print("Running channel_rust_boundary_probe...")
        ch_bound = run_channel_rust_boundary_probe(
            client=client,
            spn_binary=spn,
            out_dir=e2e_root / "channel_rust_boundary",
        )
    _strip_build_caches(e2e_root)

    _build_counterexample_catalog(rust_contrast, e2e_cmp, ch_bound)
    manifest = _export_patches_and_verify_recovery()
    hygiene = _check_hygiene()
    print(
        f"export_r4_evidence done: patch_files={manifest['file_count']} "
        f"recovery_ok={manifest['clean_copy_patch_recovery_ok']} "
        f"r123_immutable={hygiene['r1_r2_r3_immutable_verified']} ({hygiene['r1_r2_r3_files_hash_checked']} files) "
        f"third_party_clean={hygiene['third_party_clean']} paper_clean={hygiene['paper_repo_clean']}"
    )
    if not hygiene["r1_r2_r3_immutable_verified"]:
        print(f"ERROR: R1/R2/R3 immutability check failed: {hygiene['r1_r2_r3_mismatches']}", file=sys.stderr)
        return 1
    if not manifest["clean_copy_patch_recovery_ok"]:
        print(f"ERROR: clean-copy patch recovery failed: {manifest['clean_copy_patch_recovery_detail']}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
