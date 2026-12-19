"""Independent sanitized audit of historical git-snapshot experiments (Section 4).

Reads strictly from git commit ``0ddc21bba`` and snapshot ``origin/artifact-anonymous``
using read-only ``git show`` subprocess invocations. Never writes or modifies historical
objects, never accesses ``.env``, and strips all local file paths / prompts before output.
"""

from __future__ import annotations

import csv
import json
import math
import random
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

AUDIT_GIT_COMMIT = "0ddc21bba"
ARTIFACT_SNAPSHOT_REF = "origin/artifact-anonymous"

_REP_RE = re.compile(r"/rep(\d+)(?:/|$)")

HISTORICAL_BATCH_SPECS: tuple[dict[str, str], ...] = (
    {
        "batch_id": "strong-link-v28",
        "git_path": "experiments/strong-link-v28/PHASE3_RESULTS.json",
        "tool_version": "historical_v28",
        "comparison_group": "v28_four_arm_main",
        "protocol_reps": "single_rep_unique_key",
    },
    {
        "batch_id": "strong-link-v29-online",
        "git_path": "experiments/strong-link-v29-online/scored/PHASE3_RESULTS.json",
        "tool_version": "historical_v29_revised_g3",
        "comparison_group": "v29_revised_g3_online",
        "protocol_reps": "single_rep_unique_key",
    },
    {
        "batch_id": "strong-link-v29-ablation/full",
        "git_path": "experiments/strong-link-v29-ablation/full/scored/PHASE3_RESULTS.json",
        "tool_version": "historical_v29_ablation_full",
        "comparison_group": "v29_ablation_matrix",
        "protocol_reps": "single_rep_unique_key",
    },
    {
        "batch_id": "strong-link-v29-ablation/without_explore",
        "git_path": "experiments/strong-link-v29-ablation/without_explore/scored/PHASE3_RESULTS.json",
        "tool_version": "historical_v29_ablation_no_explore",
        "comparison_group": "v29_ablation_matrix",
        "protocol_reps": "single_rep_unique_key",
    },
    {
        "batch_id": "strong-link-v29-ablation/without_goal_gate",
        "git_path": "experiments/strong-link-v29-ablation/without_goal_gate/scored/PHASE3_RESULTS.json",
        "tool_version": "historical_v29_ablation_no_goal_gate",
        "comparison_group": "v29_ablation_matrix",
        "protocol_reps": "single_rep_unique_key",
    },
    {
        "batch_id": "strong-link-v29-ablation/without_diagnostics",
        "git_path": "experiments/strong-link-v29-ablation/without_diagnostics/scored/PHASE3_RESULTS.json",
        "tool_version": "historical_v29_ablation_no_diagnostics",
        "comparison_group": "v29_ablation_matrix",
        "protocol_reps": "single_rep_unique_key",
    },
)

ABLATION_CONFIGS: tuple[str, ...] = (
    "full",
    "without_explore",
    "without_goal_gate",
    "without_diagnostics",
)
MODELS_ORDER: tuple[str, ...] = ("gpt-6-luna", "glm-5.3-flash")


def _repo_root(repo_root: Path | str | None = None) -> Path:
    if repo_root is not None:
        return Path(repo_root).expanduser().resolve()
    return Path(__file__).resolve().parents[3]


def _git_show_text(repo: Path, spec: str) -> str:
    proc = subprocess.run(
        ["git", "show", spec],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if proc.returncode != 0:
        raise FileNotFoundError(f"git show {spec!r} failed: {proc.stderr.strip()}")
    return proc.stdout


def _extract_rep(raw_rec: dict[str, Any]) -> tuple[int, str]:
    if isinstance(raw_rec.get("rep"), int):
        return int(raw_rec["rep"]), "explicit_record_field"
    cand_path = str(raw_rec.get("candidate") or "")
    m = _REP_RE.search(cand_path)
    if m:
        return int(m.group(1)), "parsed_sanitized_path_segment"
    # Protocol specifies single-rep deterministic unique key; verified unique per batch after load.
    return 0, "derived_unique_single_rep"


def _derive_unknown_score_flag(rec: dict[str, Any]) -> bool:
    """Distinguish unknown/unevaluable emitted candidates (as in score.py) from real 0-coverage failures."""
    has_candidate = bool(rec.get("candidate_sha256") or rec.get("candidate"))
    evaluable = bool(rec.get("evaluable"))
    built = rec.get("built")
    if has_candidate and not evaluable and built is not False:
        return True
    statuses = rec.get("statuses") or {}
    if isinstance(statuses, dict):
        # Note: R9 'unverifiable' is expected per task manifest, whereas 'timeout'/'unknown'/'error'
        # on verifiable requirements indicates an unknown oracle result.
        for st in statuses.values():
            low = str(st or "").lower()
            if low in ("unknown", "timeout", "oracle_error", "error"):
                return True
    return False


def _sanitize_record(
    raw: dict[str, Any],
    *,
    batch_id: str,
    tool_version: str,
    comparison_group: str,
    scorer: str | None,
) -> dict[str, Any]:
    rep_val, rep_src = _extract_rep(raw)
    accepted = raw.get("accepted")
    evaluable = bool(raw.get("evaluable"))
    built = raw.get("built")
    rf = raw.get("rf")
    rc = raw.get("rc")
    has_candidate = bool(raw.get("candidate_sha256") or raw.get("candidate"))
    unknown_score = _derive_unknown_score_flag(raw)
    run_status = str(raw.get("run_status") or "unknown")
    record_status = raw.get("record_status")
    return {
        "data_source_kind": "historical_git_snapshot",
        "git_commit": AUDIT_GIT_COMMIT,
        "batch_id": batch_id,
        "tool_version": tool_version,
        "comparison_group": comparison_group,
        "scorer": scorer,
        "model": str(raw.get("model") or ""),
        "task": str(raw.get("task") or ""),
        "arm": str(raw.get("arm") or ""),
        "rep": rep_val,
        "rep_source": rep_src,
        "run_status": run_status,
        "accepted": accepted is True,
        "accepted_raw": accepted,
        "record_status": str(record_status) if record_status is not None else None,
        "stage_loss": raw.get("stage_loss"),
        "has_candidate": has_candidate,
        "candidate_sha256": raw.get("candidate_sha256"),
        "built": built,
        "behavior_ok": raw.get("behavior_ok"),
        "hang": raw.get("hang"),
        "evaluable": evaluable,
        "unknown_score": unknown_score,
        "rc": float(rc) if rc is not None else None,
        "rf": float(rf) if rf is not None else None,
        "calls": int(raw.get("calls") or 0),
        "audit_events": int(raw.get("audit_events") or 0),
        "input_tokens": int(raw["input_tokens"]) if raw.get("input_tokens") is not None else None,
        "output_tokens": int(raw["output_tokens"]) if raw.get("output_tokens") is not None else None,
        "reasoning_tokens": int(raw["reasoning_tokens"]) if raw.get("reasoning_tokens") is not None else None,
        "missing_token_fields": int(raw.get("missing_token_fields") or 0),
    }


def _recompute_group_metrics(
    records: list[dict[str, Any]],
    *,
    expected_tasks: set[str],
    declared_model_arm: dict[str, Any] | None = None,
) -> dict[str, Any]:
    planned = len(records)
    observed_tasks = {r["task"] for r in records}
    missing_tasks = sorted(expected_tasks - observed_tasks) if expected_tasks else []
    extra_tasks = sorted(observed_tasks - expected_tasks) if expected_tasks else []

    executed = sum(1 for r in records if r["run_status"] == "executed")
    budget_exhausted = sum(1 for r in records if r["run_status"] == "budget_exhausted")
    transport_error = sum(1 for r in records if r["run_status"] == "transport_error")
    other_non_executed = planned - executed - budget_exhausted - transport_error

    delivered_recs = [r for r in records if r["accepted"] is True]
    delivered_eval_recs = [r for r in delivered_recs if r["evaluable"] and r["rf"] is not None]
    delivered_uneval_recs = [r for r in delivered_recs if not (r["evaluable"] and r["rf"] is not None)]
    last_eval_recs = [r for r in records if r["evaluable"] and r["rf"] is not None]
    unknown_score_recs = [r for r in records if r["unknown_score"]]

    delivered = len(delivered_recs)
    delivered_evaluable = len(delivered_eval_recs)
    delivered_unevaluable = len(delivered_uneval_recs)
    not_delivered = planned - delivered

    build_fail = sum(1 for r in records if r["built"] is False)
    unsupported = sum(1 for r in records if r["record_status"] == "unsupported")
    unknown_score_cells = len(unknown_score_recs)

    rf_sum_delivered_raw = sum(float(r["rf"]) for r in delivered_eval_recs)
    rf_sum_last_raw = sum(float(r["rf"]) for r in last_eval_recs)

    rf_delivered_all_unrounded = (rf_sum_delivered_raw / planned) if planned > 0 else None
    rf_delivered_acc_unrounded = (
        (rf_sum_delivered_raw / delivered_evaluable) if delivered_evaluable > 0 else None
    )
    rf_last_all_unrounded = (rf_sum_last_raw / planned) if planned > 0 else None
    rf_last_eval_unrounded = (rf_sum_last_raw / len(last_eval_recs)) if last_eval_recs else None

    # score.py strict unknown distinction: null if unknown_score_cells > 0, plus explicit known lower bound.
    rf_all_strict_last = (
        rf_last_all_unrounded if (planned > 0 and unknown_score_cells == 0) else None
    )
    rf_all_known_lower_bound_last = rf_last_all_unrounded

    # Verify invariants on unrounded values.
    cardinality_ok = (delivered_evaluable <= delivered <= planned)
    identity_ok = True
    identity_diff = 0.0
    if planned > 0 and delivered_evaluable > 0 and rf_delivered_all_unrounded is not None and rf_delivered_acc_unrounded is not None:
        lhs = rf_delivered_all_unrounded * planned
        rhs = rf_delivered_acc_unrounded * delivered_evaluable
        identity_diff = abs(lhs - rhs)
        identity_ok = identity_diff <= 1e-12

    calls = sum(r["calls"] for r in records)
    audit_events = sum(r["audit_events"] for r in records)
    input_tokens_known = sum(r["input_tokens"] or 0 for r in records)
    output_tokens_known = sum(r["output_tokens"] or 0 for r in records)
    reasoning_tokens_known = sum(r["reasoning_tokens"] or 0 for r in records)
    token_fields_missing = sum(r["missing_token_fields"] for r in records)

    recomputed = {
        "planned": planned,
        "executed": executed,
        "budget_exhausted": budget_exhausted,
        "transport_error": transport_error,
        "other_non_executed": other_non_executed,
        "accepted_delivered": delivered,
        "delivered_evaluable": delivered_evaluable,
        "delivered_unevaluable": delivered_unevaluable,
        "delivered_unevaluable_tasks": [r["task"] for r in delivered_uneval_recs],
        "not_delivered": not_delivered,
        "build_fail": build_fail,
        "unsupported": unsupported,
        "unknown_score_cells": unknown_score_cells,
        "RF_delivered_all_unrounded": rf_delivered_all_unrounded,
        "RF_delivered_all": round(rf_delivered_all_unrounded, 4) if rf_delivered_all_unrounded is not None else None,
        "RF_delivered_acc_unrounded": rf_delivered_acc_unrounded,
        "RF_delivered_acc": round(rf_delivered_acc_unrounded, 4) if rf_delivered_acc_unrounded is not None else None,
        "RF_last_generated_all": round(rf_last_all_unrounded, 4) if rf_last_all_unrounded is not None else None,
        "RF_last_generated_eval": round(rf_last_eval_unrounded, 4) if rf_last_eval_unrounded is not None else None,
        "RF_last_strict_null_if_unknown": round(rf_all_strict_last, 4) if rf_all_strict_last is not None else None,
        "RF_last_known_lower_bound": round(rf_all_known_lower_bound_last, 4) if rf_all_known_lower_bound_last is not None else None,
        "identity_check_passed": cardinality_ok and identity_ok,
        "cardinality_ok": cardinality_ok,
        "identity_abs_diff": identity_diff,
        "calls": calls,
        "audit_events": audit_events,
        "input_tokens_known": input_tokens_known,
        "output_tokens_known": output_tokens_known,
        "reasoning_tokens_known": reasoning_tokens_known,
        "token_fields_missing": token_fields_missing,
        "missing_tasks": missing_tasks,
        "extra_tasks": extra_tasks,
    }

    reconciliation_diffs: list[dict[str, Any]] = []
    if isinstance(declared_model_arm, dict):
        field_map = {
            "planned": "planned",
            "executed": "executed",
            "budget_exhausted": "budget_exhausted",
            "transport_error": "transport_error",
            "accepted": "accepted_delivered",
            "delivered_evaluable": "delivered_evaluable",
            "delivered_unevaluable": "delivered_unevaluable",
            "not_delivered": "not_delivered",
            "build_fail": "build_fail",
            "RF_delivered_all": "RF_delivered_all",
            "RF_delivered_acc": "RF_delivered_acc",
            "RF_last_generated_all": "RF_last_generated_all",
            "RF_last_generated_eval": "RF_last_generated_eval",
            "calls": "calls",
            "input_tokens_known": "input_tokens_known",
            "output_tokens_known": "output_tokens_known",
            "reasoning_tokens_known": "reasoning_tokens_known",
            "token_fields_missing": "token_fields_missing",
        }
        for orig_k, new_k in field_map.items():
            if orig_k not in declared_model_arm:
                continue
            ov = declared_model_arm[orig_k]
            nv = recomputed[new_k]
            if isinstance(ov, float) and isinstance(nv, float):
                if abs(ov - nv) > 5e-4:
                    reconciliation_diffs.append({"field": orig_k, "original": ov, "recomputed": nv})
            elif ov != nv:
                reconciliation_diffs.append({"field": orig_k, "original": ov, "recomputed": nv})
    recomputed["reconciliation_diffs"] = reconciliation_diffs
    recomputed["matches_original_model_arm"] = len(reconciliation_diffs) == 0
    return recomputed


def _cluster_boot_delta(a: list[float], b: list[float], iters: int = 20000, seed: int = 7) -> dict[str, Any]:
    if not a or len(a) != len(b):
        return {"n_tasks": len(a), "mean_delta": None, "ci95": None, "excludes_zero": False}
    rng = random.Random(seed)
    n = len(a)
    diffs = [b[i] - a[i] for i in range(n)]
    mean = sum(diffs) / n
    samples: list[float] = []
    for _ in range(iters):
        idx = [rng.randrange(n) for _ in range(n)]
        samples.append(sum(diffs[i] for i in idx) / n)
    samples.sort()
    lo = samples[int(0.025 * iters)]
    hi = samples[int(0.975 * iters)]
    excludes_zero = (lo > 0.0) or (hi < 0.0)
    return {
        "n_tasks": n,
        "mean_delta": round(mean, 4),
        "ci95": [round(lo, 4), round(hi, 4)],
        "excludes_zero": excludes_zero,
    }


def _audit_ablations(
    repo: Path,
    ablation_batches: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    declared_deltas = json.loads(
        _git_show_text(repo, f"{AUDIT_GIT_COMMIT}:experiments/strong-link-v29-ablation/ABLATION_DELTAS.json")
    )

    per_config_all: dict[tuple[str, str], dict[str, float]] = {}
    per_config_eval: dict[tuple[str, str], dict[str, float]] = {}
    config_summaries: dict[str, Any] = {}

    for cfg in ABLATION_CONFIGS:
        batch_key = f"strong-link-v29-ablation/{cfg}"
        bdata = ablation_batches[batch_key]
        config_summaries[cfg] = bdata["model_arm_audit"]
        for rec in bdata["sanitized_records"]:
            model = rec["model"]
            task = rec["task"]
            val_all = float(rec["rf"]) if (rec["accepted"] and rec["evaluable"] and rec["rf"] is not None) else 0.0
            per_config_all.setdefault((cfg, model), {})[task] = val_all
            if rec["accepted"] and rec["evaluable"] and rec["rf"] is not None:
                per_config_eval.setdefault((cfg, model), {})[task] = float(rec["rf"])

    comparisons: dict[str, Any] = {}
    reconciliation_diffs: list[dict[str, Any]] = []
    declared_comp = declared_deltas.get("comparisons") or {}

    for model in MODELS_ORDER:
        full_all = per_config_all.get(("full", model), {})
        full_eval = per_config_eval.get(("full", model), {})
        for cfg in ABLATION_CONFIGS:
            if cfg == "full":
                continue
            comp_key = f"{model}/{cfg}_vs_full"
            cfg_all = per_config_all.get((cfg, model), {})
            all_tasks = sorted(full_all.keys())
            a_all = [full_all[t] for t in all_tasks]
            b_all = [cfg_all.get(t, 0.0) for t in all_tasks]
            boot_all = _cluster_boot_delta(a_all, b_all, iters=20000, seed=7)

            cfg_eval = per_config_eval.get((cfg, model), {})
            common_tasks = sorted(set(full_eval.keys()) & set(cfg_eval.keys()))
            a_common = [full_eval[t] for t in common_tasks]
            b_common = [cfg_eval[t] for t in common_tasks]
            boot_common = _cluster_boot_delta(a_common, b_common, iters=20000, seed=7)

            decl = declared_comp.get(comp_key)
            if isinstance(decl, dict):
                if decl.get("n_tasks") != boot_all["n_tasks"]:
                    reconciliation_diffs.append({"comparison": comp_key, "field": "n_tasks", "declared": decl.get("n_tasks"), "recomputed": boot_all["n_tasks"]})
                if abs(float(decl.get("mean_delta", 0.0)) - float(boot_all["mean_delta"])) > 5e-4:
                    reconciliation_diffs.append({"comparison": comp_key, "field": "mean_delta", "declared": decl.get("mean_delta"), "recomputed": boot_all["mean_delta"]})
                if bool(decl.get("excludes_zero")) != bool(boot_all["excludes_zero"]):
                    reconciliation_diffs.append({"comparison": comp_key, "field": "excludes_zero", "declared": decl.get("excludes_zero"), "recomputed": boot_all["excludes_zero"]})

            comparisons[comp_key] = {
                "all_planned_tasks": boot_all,
                "common_evaluable_tasks": boot_common,
                "declared_ablation_deltas": decl,
                "preserves_null_or_negative_result": not boot_all["excludes_zero"],
            }

    return {
        "data_source_kind": "historical_git_snapshot",
        "git_commit": AUDIT_GIT_COMMIT,
        "baseline": "full",
        "configs": list(ABLATION_CONFIGS),
        "config_summaries": config_summaries,
        "comparisons": comparisons,
        "matches_declared_ablation_deltas": len(reconciliation_diffs) == 0,
        "reconciliation_diffs": reconciliation_diffs,
    }


def _reconcile_score_py_definition(repo: Path) -> dict[str, Any]:
    """Read origin/artifact-anonymous:scripts/score.py and document exact metric differences."""
    try:
        score_src = _git_show_text(repo, f"{ARTIFACT_SNAPSHOT_REF}:scripts/score.py")
        snapshot_available = True
        has_rf_all_null_rule = "RF_all" in score_src and "RF_all_known_lower_bound" in score_src
        has_last_candidate = "candidate(cell" in score_src
    except FileNotFoundError as exc:
        snapshot_available = False
        has_rf_all_null_rule = False
        has_last_candidate = False
        score_src = str(exc)
    return {
        "snapshot_ref": ARTIFACT_SNAPSHOT_REF,
        "snapshot_available": snapshot_available,
        "score_py_has_rf_all_unknown_null_and_lower_bound": has_rf_all_null_rule,
        "score_py_evaluates_last_emitted_candidate": has_last_candidate,
        "definition_differences": [
            "v28/v29 PHASE3_RESULTS `RF_delivered_all` scores only accepted & evaluable deliveries over planned=|J|; zero for non-delivered or unevaluable.",
            "v28/v29 `RF_delivered_acc` conditions on accepted & evaluable deliveries |A|, yielding `RF_delivered_all * |J| == RF_delivered_acc * |A|`.",
            "artifact-anonymous `score.py` evaluates last emitted candidates (regardless of acceptance): sets `RF_all = None` whenever any emitted non-build-fail candidate has `coverage is None` (`unknown > 0`), and reports `RF_all_known_lower_bound` conservatively.",
        ],
        "error": None if snapshot_available else score_src,
    }


def run_historical_audit(repo_root: Path | str | None = None) -> dict[str, Any]:
    """Recompute and reconcile all Section 4 historical experiments strictly read-only from git."""
    repo = _repo_root(repo_root)
    gen_manifest = json.loads(
        _git_show_text(repo, f"{AUDIT_GIT_COMMIT}:benchmarks/GENERATION_MANIFEST.json")
    )
    expected_tasks = {str(t["task"]) for t in gen_manifest.get("tasks", []) if isinstance(t, dict) and t.get("task")}

    batches: dict[str, dict[str, Any]] = {}
    summary_rows: list[dict[str, Any]] = []
    all_identity_checks_ok = True
    all_reconciliations_ok = True

    for spec in HISTORICAL_BATCH_SPECS:
        batch_id = spec["batch_id"]
        raw_payload = json.loads(_git_show_text(repo, f"{AUDIT_GIT_COMMIT}:{spec['git_path']}"))
        declared_model_arm = raw_payload.get("model_arm") or {}
        scorer = raw_payload.get("scorer")
        raw_records = list(raw_payload.get("records") or [])

        sanitized_records = [
            _sanitize_record(
                r,
                batch_id=batch_id,
                tool_version=spec["tool_version"],
                comparison_group=spec["comparison_group"],
                scorer=str(scorer) if scorer is not None else None,
            )
            for r in raw_records
            if isinstance(r, dict)
        ]

        # Detect duplicate composite keys (model, task, arm, rep).
        key_counts: dict[tuple[str, str, str, int], int] = defaultdict(int)
        for rec in sanitized_records:
            key_counts[(rec["model"], rec["task"], rec["arm"], rec["rep"])] += 1
        duplicate_keys = [
            {"model": k[0], "task": k[1], "arm": k[2], "rep": k[3], "count": cnt}
            for k, cnt in sorted(key_counts.items())
            if cnt > 1
        ]

        grouped: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for rec in sanitized_records:
            grouped[(rec["model"], rec["arm"])].append(rec)

        model_arm_audit: dict[str, Any] = {}
        # Preserve declared order then sorted remaining keys.
        ordered_keys: list[str] = list(declared_model_arm.keys())
        for m, a in sorted(grouped.keys()):
            k = f"{m}/{a}"
            if k not in ordered_keys:
                ordered_keys.append(k)

        for key_str in ordered_keys:
            m, a = key_str.split("/", 1)
            recs = grouped.get((m, a), [])
            decl = declared_model_arm.get(key_str)
            metrics = _recompute_group_metrics(
                recs,
                expected_tasks=expected_tasks,
                declared_model_arm=decl if isinstance(decl, dict) else None,
            )
            model_arm_audit[key_str] = metrics
            if not metrics["identity_check_passed"]:
                all_identity_checks_ok = False
            if not metrics["matches_original_model_arm"]:
                all_reconciliations_ok = False

            summary_rows.append(
                {
                    "data_source_kind": "historical_git_snapshot",
                    "git_commit": AUDIT_GIT_COMMIT,
                    "batch_id": batch_id,
                    "tool_version": spec["tool_version"],
                    "comparison_group": spec["comparison_group"],
                    "model": m,
                    "arm": a,
                    **{k: v for k, v in metrics.items() if k not in ("reconciliation_diffs", "delivered_unevaluable_tasks", "missing_tasks", "extra_tasks")},
                    "delivered_unevaluable_tasks": ";".join(metrics["delivered_unevaluable_tasks"]),
                }
            )

        batches[batch_id] = {
            "batch_id": batch_id,
            "data_source_kind": "historical_git_snapshot",
            "git_commit": AUDIT_GIT_COMMIT,
            "tool_version": spec["tool_version"],
            "comparison_group": spec["comparison_group"],
            "selection_rule": raw_payload.get("selection_rule"),
            "scorer": scorer,
            "binary_sha256": raw_payload.get("binary_sha256"),
            "instrument_sha256": raw_payload.get("instrument_sha256"),
            "binding_sha256": raw_payload.get("binding_sha256"),
            "record_count": len(sanitized_records),
            "duplicate_keys": duplicate_keys,
            "model_arm_audit": model_arm_audit,
            "sanitized_records": sanitized_records,
        }

    ablation_audit = _audit_ablations(repo, batches)
    if not ablation_audit["matches_declared_ablation_deltas"]:
        all_reconciliations_ok = False

    v28_vs_v29_g3_separation = {
        "same_version_comparable": False,
        "reason": (
            "strong-link-v28 G3_concir used historical_v28, whereas strong-link-v29-online G3_concir "
            "used historical_v29_revised_g3 after changing prompts/repair gates; they must be reported separately."
        ),
        "v28_g3": {
            "batch_id": "strong-link-v28",
            "tool_version": "historical_v28",
            "gpt-6-luna": batches["strong-link-v28"]["model_arm_audit"]["gpt-6-luna/G3_concir"],
            "glm-5.3-flash": batches["strong-link-v28"]["model_arm_audit"]["glm-5.3-flash/G3_concir"],
        },
        "v29_online_g3": {
            "batch_id": "strong-link-v29-online",
            "tool_version": "historical_v29_revised_g3",
            "gpt-6-luna": batches["strong-link-v29-online"]["model_arm_audit"]["gpt-6-luna/G3_concir"],
            "glm-5.3-flash": batches["strong-link-v29-online"]["model_arm_audit"]["glm-5.3-flash/G3_concir"],
        },
    }

    return {
        "schema": "concir-r1-historical-audit/1",
        "data_source_kind": "historical_git_snapshot",
        "git_commit": AUDIT_GIT_COMMIT,
        "expected_task_count": len(expected_tasks),
        "all_identity_checks_ok": all_identity_checks_ok,
        "all_reconciliations_ok": all_reconciliations_ok,
        "score_py_reconciliation": _reconcile_score_py_definition(repo),
        "v28_vs_v29_g3_separation": v28_vs_v29_g3_separation,
        "ablation_audit": ablation_audit,
        "batches": batches,
        "summary_rows": summary_rows,
    }


def export_historical_audit_files(
    out_dir: Path | str,
    *,
    repo_root: Path | str | None = None,
) -> dict[str, Path]:
    """Run the sanitized historical audit and write JSON + CSV deliverables."""
    audit = run_historical_audit(repo_root=repo_root)
    dest = Path(out_dir).expanduser().resolve()
    dest.mkdir(parents=True, exist_ok=True)

    json_path = dest / "historical_audit.json"
    json_path.write_text(json.dumps(audit, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    csv_path = dest / "historical_audit_summary.csv"
    rows = audit["summary_rows"]
    if rows:
        fieldnames = list(rows[0].keys())
        with csv_path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fieldnames)
            writer.writeheader()
            for r in rows:
                writer.writerow(r)
    return {"json": json_path, "csv": csv_path}
