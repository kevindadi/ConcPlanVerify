"""Independent standalone recomputation of R4 RC, RF, rf_all_contribution, and delivery_lower_bound.

Does NOT import FrozenEvaluator or rust_clause_evaluator; reads only exported JSON evidence files.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
EVIDENCE_DIR = REPO_ROOT / "docs" / "review" / "r4_evidence"


def _norm_outcome(raw: Any) -> str:
    s = str(raw or "unknown").strip().lower()
    if s in {"pass", "valid", "ok", "true", "conformant"}:
        return "pass"
    if s in {"fail", "violation", "false"}:
        return "fail"
    if s in {"unwitnessed_bounded", "bounded_unwitnessed"}:
        return "unwitnessed_bounded"
    if s in {"truncated", "bounded_truncated"}:
        return "truncated"
    if s in {"unsupported", "model_only"}:
        return "unsupported"
    if s in {"unmapped", "missing"}:
        return "unmapped"
    if s in {"compile_error", "fail_compile"}:
        return "compile_error"
    if s in {"error", "tool_error", "protocol_error", "invalid", "extract_error"}:
        return "error"
    return "unknown"


def _recompute_from_clause_statuses(statuses: dict[str, str], total: int | None = None) -> tuple[float | None, float | None]:
    vals = list(statuses.values())
    n = total if (total is not None and total > 0) else len(vals)
    if n <= 0 or not vals:
        return None, None
    cov = sum(1 for v in vals if _norm_outcome(v) in {"pass", "fail", "unwitnessed_bounded"})
    sat = sum(1 for v in vals if _norm_outcome(v) == "pass")
    return round(cov / n, 4), round(sat / n, 4)


def _check_cir_record(label: str, rec: dict[str, Any], discrepancies: list[dict[str, Any]]) -> dict[str, Any]:
    ev_status = str(rec.get("evaluator_status") or "").lower()
    cs = dict(rec.get("clause_scores") or {})
    statuses = dict(cs.get("clause_statuses") or {})
    total = cs.get("total_clauses")
    emitted = bool(rec.get("emitted_candidate", True))
    accepted = bool(rec.get("method_accepted", False))

    if not emitted or ev_status in {"no_candidate", "invalid_eval_config", "evaluator_unavailable"} or ev_status.startswith("invalid_candidate"):
        exp_rc = None
        exp_rf = None
    elif not bool(rec.get("evaluable", True)):
        exp_rc = None
        exp_rf = None
    else:
        exp_rc, exp_rf = _recompute_from_clause_statuses(statuses, total)

    obs_rc = rec.get("clause_rc")
    obs_rf = rec.get("clause_rf")
    ok_rc = (exp_rc == obs_rc) if (exp_rc is None or obs_rc is None) else abs(exp_rc - obs_rc) <= 1e-4
    ok_rf = (exp_rf == obs_rf) if (exp_rf is None or obs_rf is None) else abs(exp_rf - obs_rf) <= 1e-4

    exp_contrib: float | None
    if ev_status == "no_candidate" or ev_status.startswith("invalid_candidate"):
        exp_contrib = 0.0
    elif ev_status in {"invalid_eval_config", "evaluator_unavailable"}:
        exp_contrib = None
    elif not bool(rec.get("evaluable", True)):
        exp_contrib = None
    else:
        exp_contrib = round(exp_rf, 4) if (accepted and exp_rf is not None) else 0.0

    obs_contrib = rec.get("rf_all_contribution")
    ok_contrib = (exp_contrib == obs_contrib) if (exp_contrib is None or obs_contrib is None) else abs(exp_contrib - obs_contrib) <= 1e-4

    exp_dlb = 0.0 if (exp_contrib is None and not accepted and ev_status != "invalid_eval_config") else exp_contrib
    obs_dlb = rec.get("delivery_lower_bound")
    ok_dlb = (exp_dlb == obs_dlb) if (exp_dlb is None or obs_dlb is None) else abs(exp_dlb - obs_dlb) <= 1e-4

    ok = ok_rc and ok_rf and ok_contrib and ok_dlb
    entry = {
        "label": label,
        "kind": "cir",
        "ok": ok,
        "expected": {"rc": exp_rc, "rf": exp_rf, "rf_all_contribution": exp_contrib, "delivery_lower_bound": exp_dlb},
        "observed": {"rc": obs_rc, "rf": obs_rf, "rf_all_contribution": obs_contrib, "delivery_lower_bound": obs_dlb},
    }
    if not ok:
        discrepancies.append(entry)
    return entry


def _check_rust_record(label: str, rec: dict[str, Any], discrepancies: list[dict[str, Any]]) -> dict[str, Any]:
    statuses = dict(rec.get("clause_statuses") or {})
    total = (rec.get("clause_evaluation") or {}).get("total_clauses")
    exp_rc, exp_rf = _recompute_from_clause_statuses(statuses, total)
    static_st = str(rec.get("static_status") or "").lower()
    accepted = bool(rec.get("method_accepted", False))
    exp_dlb = 0.0 if (not accepted or static_st in {"fail_compile", "extract_error", "error", "invalid"}) else (0.0 if exp_rf is None else round(exp_rf, 4))

    obs_rc = rec.get("rc")
    obs_rf = rec.get("rf")
    obs_dlb = rec.get("delivery_lower_bound")
    ok_rc = (exp_rc == obs_rc) if (exp_rc is None or obs_rc is None) else abs(exp_rc - obs_rc) <= 1e-4
    ok_rf = (exp_rf == obs_rf) if (exp_rf is None or obs_rf is None) else abs(exp_rf - obs_rf) <= 1e-4
    ok_dlb = (exp_dlb == obs_dlb) if (exp_dlb is None or obs_dlb is None) else abs(exp_dlb - obs_dlb) <= 1e-4

    # Cross-check clause_evaluation sub-dict matches top-level.
    ce = rec.get("clause_evaluation")
    ok_ce = True
    if isinstance(ce, dict):
        ok_ce = (ce.get("rc") == obs_rc and ce.get("rf") == obs_rf and ce.get("delivery_lower_bound") == obs_dlb)

    ok = ok_rc and ok_rf and ok_dlb and ok_ce
    entry = {
        "label": label,
        "kind": "rust",
        "ok": ok,
        "expected": {"rc": exp_rc, "rf": exp_rf, "delivery_lower_bound": exp_dlb},
        "observed": {"rc": obs_rc, "rf": obs_rf, "delivery_lower_bound": obs_dlb},
    }
    if not ok:
        discrepancies.append(entry)
    return entry


def main() -> int:
    checked: list[dict[str, Any]] = []
    discrepancies: list[dict[str, Any]] = []

    cf_path = EVIDENCE_DIR / "offline_control_flow_results.json"
    if cf_path.is_file():
        cf = json.loads(cf_path.read_text(encoding="utf-8"))
        for r in cf.get("records") or []:
            checked.append(_check_cir_record(f"control_flow:{r['task_id']}:{r['arm_id']}", r, discrepancies))

    ab_path = EVIDENCE_DIR / "ablation_scenarios.json"
    if ab_path.is_file():
        ab = json.loads(ab_path.read_text(encoding="utf-8"))
        for scen, body in (ab.get("scenarios") or {}).items():
            for arm_id, r in (body.get("arms") or {}).items():
                checked.append(_check_cir_record(f"ablation:{scen}:{arm_id}", r, discrepancies))

    rm_path = EVIDENCE_DIR / "rust_common_eval_matrix.json"
    if rm_path.is_file():
        rm = json.loads(rm_path.read_text(encoding="utf-8"))
        for r in rm.get("records") or []:
            checked.append(_check_rust_record(f"invariance:{r['arm_id']}:{r.get('variant')}", r, discrepancies))

    rc_path = EVIDENCE_DIR / "e2e_artifacts" / "rust_contrast" / "rust_task_lock_order_contrast.json"
    if rc_path.is_file():
        rc = json.loads(rc_path.read_text(encoding="utf-8"))
        for vname, r in (rc.get("variants") or {}).items():
            checked.append(_check_rust_record(f"rust_contrast:{vname}", r, discrepancies))

    e2e_path = EVIDENCE_DIR / "e2e_artifacts" / "e2e_rust_comparison" / "e2e_rust_comparison.json"
    if e2e_path.is_file():
        e2e = json.loads(e2e_path.read_text(encoding="utf-8"))
        for reg, arms in (e2e.get("regimes") or {}).items():
            for arm_id, r in (arms or {}).items():
                checked.append(_check_rust_record(f"e2e_rust:{reg}:{arm_id}", r, discrepancies))

    ch_path = EVIDENCE_DIR / "e2e_artifacts" / "channel_rust_boundary" / "channel_rust_boundary.json"
    if ch_path.is_file():
        ch = json.loads(ch_path.read_text(encoding="utf-8"))
        for k in ("cir_trace_r3_action_sequence", "cir_trace_r4_channel_delivery", "mpsc_split_handles_r4"):
            if isinstance(ch.get(k), dict):
                checked.append(_check_rust_record(f"channel_boundary:{k}", ch[k], discrepancies))

    report = {
        "schema": "concir-r4-independent-metric-audit/1",
        "records_checked": len(checked),
        "discrepancy_count": len(discrepancies),
        "discrepancies": discrepancies,
        "checks": checked,
    }
    out_path = EVIDENCE_DIR / "independent_metric_audit.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"independent_metric_audit: checked={len(checked)} discrepancies={len(discrepancies)}")
    return 0 if not discrepancies else 1


if __name__ == "__main__":
    sys.exit(main())
