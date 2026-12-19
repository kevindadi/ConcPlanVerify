"""Standalone common Rust clause evaluator invariant to evaluation arm or method acceptance."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from ..code_verify.spn_mir import (
    _detect_spn_toolchain,
    _format_spn_path,
    _inject_toolchain_runtime_env,
)
from ..core.concir_client import ConcirClient
from ..core.toolchain import find_spn
from .frozen_evaluator import (
    EVALUATOR_VERSION,
    FrozenEvaluationSpec,
    FrozenEvaluator,
    _thaw,
)


def _known_contract_predicate_ids(frozen_contract: dict[str, Any]) -> set[str]:
    known: set[str] = {"weak_simulation"}
    for p in frozen_contract.get("properties") or []:
        if isinstance(p, dict) and p.get("id"):
            known.add(str(p["id"]).strip())
            if str(p.get("kind") or "").strip().lower() == "deadlock_free":
                known.add("deadlock_free")
    for pr in frozen_contract.get("preserved") or []:
        if isinstance(pr, dict):
            pid = str(pr.get("id") or pr.get("description") or "").strip()
            if pid:
                known.add(pid)
    return known


def _check_duplicate_predicate_ids(frozen_contract: dict[str, Any]) -> list[str]:
    seen: set[str] = set()
    dups: list[str] = []
    for prop in frozen_contract.get("properties") or []:
        if isinstance(prop, dict) and prop.get("id"):
            pid = str(prop["id"]).strip()
            if pid in seen:
                dups.append(pid)
            seen.add(pid)
    for pres in frozen_contract.get("preserved") or []:
        if isinstance(pres, dict):
            pid = str(pres.get("id") or pres.get("description") or "").strip()
            if pid:
                if pid in seen:
                    dups.append(pid)
                seen.add(pid)
    return sorted(set(dups))


def evaluate_rust_crate_against_clauses(
    *,
    crate_dir: Path | str,
    spec_program: dict[str, Any],
    frozen_contract: dict[str, Any] | None = None,
    clauses: list[str] | dict[str, Any] | None = None,
    clause_to_predicates: dict[str, list[str]] | None = None,
    eval_spec: FrozenEvaluationSpec | None = None,
    concir_client: ConcirClient,
    spn_binary: Path | str | None = None,
    arm_id: str = "unspecified",
    method_accepted: bool = False,
    out_dir: Path | str | None = None,
    timeout: float = 120.0,
    strict_mapping: bool = True,
) -> dict[str, Any]:
    """Evaluate a Rust crate independently against a frozen spec/contract and clause mapping.

    By construction, evaluation logic ignores ``arm_id`` and ``method_accepted`` and
    only records them as output metadata after scoring.
    """
    contract_sha256: str | None = None
    eval_spec_sha256: str | None = None
    if eval_spec is not None:
        derived_map = eval_spec.verify_integrity()
        contract_sha256 = eval_spec.contract_sha256
        eval_spec_sha256 = eval_spec.eval_spec_sha256
        frozen_contract = _thaw(eval_spec.frozen_contract)
        clauses = dict(eval_spec.requirements_clauses)
        if clause_to_predicates is not None and dict(clause_to_predicates) != derived_map:
            raise ValueError(
                f"clause_to_predicates mismatch against FrozenEvaluationSpec: supplied={clause_to_predicates} != derived={derived_map}"
            )
        clause_to_predicates = derived_map
    else:
        if frozen_contract is None or clauses is None or clause_to_predicates is None:
            raise ValueError(
                "must provide either eval_spec or all of (frozen_contract, clauses, clause_to_predicates)"
            )
        frozen_contract = _thaw(frozen_contract)
        if strict_mapping:
            dups = _check_duplicate_predicate_ids(frozen_contract)
            if dups:
                raise ValueError(f"duplicate predicate id(s) in frozen_contract: {dups}")

    known_ids = _known_contract_predicate_ids(frozen_contract)
    dangling = sorted(
        {
            str(pid).strip()
            for plist in clause_to_predicates.values()
            for pid in plist
            if str(pid).strip() not in known_ids
        }
    )
    if strict_mapping and dangling:
        raise ValueError(f"dangling predicate reference(s) not declared in frozen_contract: {dangling}")

    crate_path = Path(crate_dir).expanduser().resolve()
    spn_path = Path(spn_binary).expanduser().resolve() if spn_binary is not None else find_spn()

    def _finalize(
        *,
        static_status: str,
        predicate_outcomes: dict[str, str],
        refinement_report: dict[str, Any] | None = None,
        failure_category: str | None = None,
        eval_provenance: dict[str, Any] | None = None,
        extraction_completeness: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any]:
        scores = FrozenEvaluator.compute_clause_scores(
            clauses=clauses,
            clause_to_predicates=clause_to_predicates,
            predicate_outcomes=predicate_outcomes,
        )
        rf_val = scores["rf"]
        dlb = 0.0 if (not method_accepted or static_status in {"fail_compile", "extract_error", "error", "invalid"}) else (0.0 if rf_val is None else round(rf_val, 4))
        rep = refinement_report or {}
        checks = dict(rep.get("checks") or {})
        check_statuses = dict(rep.get("check_statuses") or {})
        clause_eval = {
            "rc": scores["rc"],
            "rf": scores["rf"],
            "delivery_lower_bound": dlb,
            "clause_statuses": scores["clause_statuses"],
            "clause_counts": scores["counts"],
            "total_clauses": scores.get("total_clauses"),
            "covered_clauses": scores.get("covered_clauses"),
            "satisfied_clauses": scores.get("satisfied_clauses"),
        }
        refinement_sim = {
            "refinement_outcome": rep.get("outcome") if rep else None,
            "weak_simulation": check_statuses.get("weak_simulation", checks.get("weak_simulation")),
            "hole_purity": check_statuses.get("hole_purity", checks.get("hole_purity")),
            "deadlock_free": check_statuses.get("deadlock_free", checks.get("deadlock_free")),
            "lock_divergence_free": check_statuses.get("lock_divergence_free", checks.get("lock_divergence_free")),
            "preserved_goals": check_statuses.get("preserved_goals", checks.get("preserved_goals")),
        }
        ext_comp = dict(
            extraction_completeness
            or {
                "static_status": static_status,
                "truncated": None,
                "lock_attribution_complete": None,
                "completion_semantics": None,
                "tracked_functions": [],
                "extraction_warnings": list(rep.get("extraction_warnings") or []),
            }
        )
        return {
            "schema": "concir-rust-clause-eval/2",
            "evaluator_version": EVALUATOR_VERSION,
            "arm_id": str(arm_id),
            "method_accepted": bool(method_accepted),
            "crate_dir": str(crate_path),
            "contract_sha256": contract_sha256,
            "eval_spec_sha256": eval_spec_sha256,
            "static_status": static_status,
            "failure_category": failure_category,
            "rc": scores["rc"],
            "rf": scores["rf"],
            "delivery_lower_bound": dlb,
            "clause_statuses": scores["clause_statuses"],
            "clause_counts": scores["counts"],
            "predicate_outcomes": predicate_outcomes,
            "clause_evaluation": clause_eval,
            "refinement_simulation": refinement_sim,
            "extraction_completeness": ext_comp,
            "eval_provenance": eval_provenance or {},
            "refinement_report": refinement_report,
            "error": error,
        }

    if not (crate_path / "Cargo.toml").is_file():
        preds = {pid: ("UNMAPPED" if pid not in known_ids else "ERROR") for plist in clause_to_predicates.values() for pid in plist}
        return _finalize(
            static_status="error",
            failure_category="missing_manifest",
            predicate_outcomes=preds,
            error=f"missing Cargo.toml in {crate_path}",
        )

    if spn_path is None or not spn_path.is_file():
        preds = {pid: ("UNMAPPED" if pid not in known_ids else "UNKNOWN") for plist in clause_to_predicates.values() for pid in plist}
        return _finalize(
            static_status="unknown",
            failure_category="missing_spn",
            predicate_outcomes=preds,
            error="spn binary unavailable for Rust MIR extraction",
        )

    if out_dir is not None:
        work_root = Path(out_dir).expanduser().resolve()
        work_root.mkdir(parents=True, exist_ok=True)
        return _eval_in_dir(
            work_root=work_root,
            crate_path=crate_path,
            spn_path=spn_path,
            spec_program=spec_program,
            frozen_contract=frozen_contract,
            clause_to_predicates=clause_to_predicates,
            known_ids=known_ids,
            concir_client=concir_client,
            timeout=timeout,
            finalize=_finalize,
        )

    with tempfile.TemporaryDirectory() as td:
        return _eval_in_dir(
            work_root=Path(td),
            crate_path=crate_path,
            spn_path=spn_path,
            spec_program=spec_program,
            frozen_contract=frozen_contract,
            clause_to_predicates=clause_to_predicates,
            known_ids=known_ids,
            concir_client=concir_client,
            timeout=timeout,
            finalize=_finalize,
        )


def _eval_in_dir(
    *,
    work_root: Path,
    crate_path: Path,
    spn_path: Path,
    spec_program: dict[str, Any],
    frozen_contract: dict[str, Any],
    clause_to_predicates: dict[str, list[str]],
    known_ids: set[str],
    concir_client: ConcirClient,
    timeout: float,
    finalize: Any,
) -> dict[str, Any]:
    impl_net_path = work_root / "impl_net.json"
    spec_path = work_root / "spec.json"
    contract_path = work_root / "frozen_contract.json"
    ref_out_path = work_root / "refinement.json"
    spec_path.write_text(json.dumps(spec_program, indent=2), encoding="utf-8")
    contract_path.write_text(json.dumps(frozen_contract, indent=2), encoding="utf-8")

    env = dict(os.environ)
    tc = _detect_spn_toolchain(spn_path)
    if not _inject_toolchain_runtime_env(env, tc):
        preds = {pid: ("UNMAPPED" if pid not in known_ids else "UNKNOWN") for plist in clause_to_predicates.values() for pid in plist}
        return finalize(
            static_status="unknown",
            failure_category="missing_toolchain",
            predicate_outcomes=preds,
            error=f"configured SPN Rust toolchain '{tc}' not installed",
        )
    env["RUSTC_WRAPPER"] = str(spn_path)
    env["SPN_FLAGS"] = f"--export-concir-net {_format_spn_path(impl_net_path)}"
    env["CARGO_TARGET_DIR"] = str(work_root / "target-spn")
    env["CARGO_NET_OFFLINE"] = "true"

    proc = subprocess.run(
        ["cargo", "check", "--offline", "--no-default-features"],
        cwd=str(crate_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        preds = {pid: ("UNMAPPED" if pid not in known_ids else "COMPILE_ERROR") for plist in clause_to_predicates.values() for pid in plist}
        return finalize(
            static_status="fail_compile",
            failure_category="compile_error",
            predicate_outcomes=preds,
            error=f"cargo/spn compile failed (rc={proc.returncode}): {proc.stderr.strip()[:500]}",
        )
    if not impl_net_path.is_file():
        preds = {pid: ("UNMAPPED" if pid not in known_ids else "ERROR") for plist in clause_to_predicates.values() for pid in plist}
        return finalize(
            static_status="extract_error",
            failure_category="extract_error",
            predicate_outcomes=preds,
            error="cargo check exited 0 but SPN did not emit impl_net.json",
        )

    ref_res = concir_client.verify_refinement(
        spec_path,
        impl_net_path,
        contract_path=contract_path,
        out_path=ref_out_path,
    )
    payload = ref_res.payload or {}
    outcome = str(payload.get("outcome") or ref_res.status or "unknown").lower()
    check_statuses = dict(payload.get("check_statuses") or {})
    obligations_by_id = {
        str(ob.get("id")): ob
        for ob in (payload.get("obligation_results") or [])
        if isinstance(ob, dict) and ob.get("id")
    }
    impl_net_json = json.loads(impl_net_path.read_text(encoding="utf-8"))
    truncated = bool(impl_net_json.get("truncated", False))

    all_preds = {str(pid) for plist in clause_to_predicates.values() for pid in plist}
    predicate_outcomes: dict[str, str] = {}
    per_pred_prov: dict[str, Any] = {}

    def _map_status(raw: str, scope: str) -> str:
        low = str(raw or "unknown").strip().lower()
        if scope == "model_only" or low == "unsupported":
            return "UNSUPPORTED"
        if low == "pass":
            return "PASS"
        if low == "fail":
            return "FAIL"
        if low == "invalid":
            return "ERROR"
        if low == "unknown":
            return "TRUNCATED" if truncated else "UNKNOWN"
        return "UNKNOWN"

    for pid in sorted(all_preds):
        if pid not in known_ids:
            predicate_outcomes[pid] = "UNMAPPED"
            per_pred_prov[pid] = {"scope": "unmapped", "source": "contract_validation"}
            continue
        if outcome in {"invalid", "error", "tool_error", "protocol_error"}:
            predicate_outcomes[pid] = "ERROR"
            per_pred_prov[pid] = {"scope": "impl", "source": f"refinement_outcome:{outcome}"}
            continue
        if pid in obligations_by_id:
            ob = obligations_by_id[pid]
            sc = str(ob.get("scope") or "impl")
            predicate_outcomes[pid] = _map_status(str(ob.get("status") or "unknown"), sc)
            per_pred_prov[pid] = {
                "scope": sc,
                "kind": ob.get("kind"),
                "complete": ob.get("complete"),
                "evidence_ref": ob.get("evidence_ref"),
            }
            continue
        if pid == "deadlock_free" and "deadlock_free" in check_statuses:
            sc = "impl"
            predicate_outcomes[pid] = _map_status(str(check_statuses["deadlock_free"]), sc)
            per_pred_prov[pid] = {"scope": sc, "source": "check_statuses.deadlock_free"}
            continue
        if pid == "weak_simulation" and "weak_simulation" in check_statuses:
            sc = "impl"
            predicate_outcomes[pid] = _map_status(str(check_statuses["weak_simulation"]), sc)
            per_pred_prov[pid] = {"scope": sc, "source": "check_statuses.weak_simulation"}
            continue
        predicate_outcomes[pid] = "TRUNCATED" if truncated else "UNKNOWN"
        per_pred_prov[pid] = {"scope": "missing_backend_result", "evidence_ref": None}

    extraction_completeness = {
        "static_status": outcome,
        "truncated": truncated,
        "lock_attribution_complete": impl_net_json.get("lock_attribution_complete"),
        "completion_semantics": impl_net_json.get("completion_semantics"),
        "tracked_functions": list(impl_net_json.get("tracked_functions") or []),
        "extraction_warnings": list(impl_net_json.get("extraction_warnings") or payload.get("extraction_warnings") or []),
    }

    return finalize(
        static_status=outcome,
        failure_category=("invalid_impl_net" if outcome == "invalid" else None),
        predicate_outcomes=predicate_outcomes,
        refinement_report=payload,
        extraction_completeness=extraction_completeness,
        eval_provenance={
            "scope": "impl",
            "obligation_results_count": len(obligations_by_id),
            "per_predicate": per_pred_prov,
        },
        error=ref_res.error,
    )
