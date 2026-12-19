"""Fair offline 10-arm experiment matrix, external importer, fairness checks, and cluster bootstrap."""

from __future__ import annotations

import json
import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .frozen_evaluator import EVALUATOR_VERSION


@dataclass(frozen=True)
class EvaluationArmSpec:
    arm_id: str
    label: str
    generation_feedback_channels: tuple[str, ...]
    generation_gates_enabled: dict[str, bool]
    post_hoc_evaluator_version: str
    budget_policy: dict[str, Any]
    stopping_rule: str
    retry_policy: dict[str, Any]
    billing_rule: str
    ablation_note: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "arm_id": self.arm_id,
            "label": self.label,
            "generation_feedback_channels": list(self.generation_feedback_channels),
            "generation_gates_enabled": dict(self.generation_gates_enabled),
            "post_hoc_evaluator_version": self.post_hoc_evaluator_version,
            "budget_policy": dict(self.budget_policy),
            "stopping_rule": self.stopping_rule,
            "retry_policy": dict(self.retry_policy),
            "billing_rule": self.billing_rule,
            "ablation_note": self.ablation_note,
        }


EVALUATION_ARMS: tuple[EvaluationArmSpec, ...] = (
    EvaluationArmSpec(
        arm_id="A0_direct_gen",
        label="Direct one-shot generation",
        generation_feedback_channels=(),
        generation_gates_enabled={"explore": False, "req_preservation": False, "localization": False},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"max_model_calls": 1, "max_repair_rounds": 0},
        stopping_rule="first_emitted_candidate",
        retry_policy={"transport_retries": 2},
        billing_rule="sum_known_input_and_output_tokens_separately_track_reasoning_and_missing",
        ablation_note="Baseline without feedback; scored by same frozen post-hoc evaluator.",
    ),
    EvaluationArmSpec(
        arm_id="A1_self_check",
        label="Self-check iterative refinement",
        generation_feedback_channels=("self_critique",),
        generation_gates_enabled={"explore": False, "req_preservation": False, "localization": False},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"max_model_calls": 4, "max_repair_rounds": 2},
        stopping_rule="self_approved_or_budget_exhausted",
        retry_policy={"transport_retries": 2},
        billing_rule="sum_known_input_and_output_tokens_separately_track_reasoning_and_missing",
        ablation_note="Self-critique only during generation.",
    ),
    EvaluationArmSpec(
        arm_id="A2_tool_feedback",
        label="Compiler + runtime test feedback",
        generation_feedback_channels=("cargo_compiler", "unit_test_runtime"),
        generation_gates_enabled={"explore": False, "req_preservation": False, "localization": False},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"max_model_calls": 4, "max_repair_rounds": 2},
        stopping_rule="cargo_and_tests_pass_or_budget_exhausted",
        retry_policy={"transport_retries": 2},
        billing_rule="sum_known_input_and_output_tokens_separately_track_reasoning_and_missing",
        ablation_note="Standard compile/test loop without formal model exploration.",
    ),
    EvaluationArmSpec(
        arm_id="A3_nl_conc_plan",
        label="Natural-language concurrent planning (unverified)",
        generation_feedback_channels=("nl_design_review",),
        generation_gates_enabled={"explore": False, "req_preservation": True, "localization": False},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"max_model_calls": 6, "max_repair_rounds": 2},
        stopping_rule="nl_plan_and_code_emitted",
        retry_policy={"transport_retries": 2},
        billing_rule="sum_known_input_and_output_tokens_separately_track_reasoning_and_missing",
        ablation_note="Planning decomposition in NL without bounded state exploration.",
    ),
    EvaluationArmSpec(
        arm_id="A4_req_feedback_only",
        label="Frozen requirement feedback only (no localization)",
        generation_feedback_channels=("overall_requirement_verdict",),
        generation_gates_enabled={"explore": True, "req_preservation": True, "localization": False},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"max_model_calls": 6, "max_repair_rounds": 2},
        stopping_rule="evaluator_or_verifier_pass_or_budget",
        retry_policy={"transport_retries": 2},
        billing_rule="sum_known_input_and_output_tokens_separately_track_reasoning_and_missing",
        ablation_note="Pass/fail requirement verdict without clause/span localization.",
    ),
    EvaluationArmSpec(
        arm_id="A5_v8_full",
        label="Full v8 ConcPlanVerify pipeline",
        generation_feedback_channels=("scir_explore", "req_diff_gate", "spn_mir_refinement", "o3_data_guard"),
        generation_gates_enabled={"explore": True, "req_preservation": True, "localization": True},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"max_model_calls": 8, "max_repair_rounds": 3, "max_escalations": 1},
        stopping_rule="plan_approved_and_static_refinement_pass",
        retry_policy={"transport_retries": 2},
        billing_rule="sum_known_input_and_output_tokens_separately_track_reasoning_and_missing",
        ablation_note="Full pipeline; post-hoc scorer remains independent from internal PlanBundle gate.",
    ),
    EvaluationArmSpec(
        arm_id="A6_v8_no_explore",
        label="v8 ablation without bounded state-space exploration",
        generation_feedback_channels=("static_validate", "req_diff_gate", "spn_mir_refinement", "o3_data_guard"),
        generation_gates_enabled={"explore": False, "req_preservation": True, "localization": True},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"max_model_calls": 8, "max_repair_rounds": 3, "max_escalations": 1},
        stopping_rule="static_refinement_pass_without_explore_gate",
        retry_policy={"transport_retries": 2},
        billing_rule="sum_known_input_and_output_tokens_separately_track_reasoning_and_missing",
        ablation_note="Disables generation-time exploration gate ONLY; post-hoc evaluator unchanged.",
    ),
    EvaluationArmSpec(
        arm_id="A7_v8_no_req_preservation",
        label="v8 ablation without backtrack requirement-preservation diff gate",
        generation_feedback_channels=("scir_explore", "spn_mir_refinement", "o3_data_guard"),
        generation_gates_enabled={"explore": True, "req_preservation": False, "localization": True},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"max_model_calls": 8, "max_repair_rounds": 3, "max_escalations": 1},
        stopping_rule="plan_and_static_refinement_pass",
        retry_policy={"transport_retries": 2},
        billing_rule="sum_known_input_and_output_tokens_separately_track_reasoning_and_missing",
        ablation_note="Disables generation-time requirement preservation gate ONLY; post-hoc evaluator still checks full frozen contract.",
    ),
    EvaluationArmSpec(
        arm_id="A8_v8_no_localization",
        label="v8 ablation without span/clause/witness localization",
        generation_feedback_channels=("scir_explore_unlocalized", "req_diff_gate"),
        generation_gates_enabled={"explore": True, "req_preservation": True, "localization": False},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"max_model_calls": 8, "max_repair_rounds": 3, "max_escalations": 1},
        stopping_rule="plan_and_static_refinement_pass",
        retry_policy={"transport_retries": 2},
        billing_rule="sum_known_input_and_output_tokens_separately_track_reasoning_and_missing",
        ablation_note="Disables localization/diagnostic hints during generation ONLY; post-hoc evaluator unchanged.",
    ),
    EvaluationArmSpec(
        arm_id="A9_external_agent",
        label="External autonomous coding agent (artifact import only)",
        generation_feedback_channels=("external_agent_workspace",),
        generation_gates_enabled={"explore": False, "req_preservation": False, "localization": False},
        post_hoc_evaluator_version=EVALUATOR_VERSION,
        budget_policy={"recorded_by_agent_harness": True},
        stopping_rule="external_agent_termination",
        retry_policy={"none_added_by_harness": True},
        billing_rule="external_agent_reported_tokens_and_wall_ms",
        ablation_note="Must import genuine external agent traces & artifacts; leaves status='not_executed' when absent.",
    ),
)

ARMS_BY_ID: dict[str, EvaluationArmSpec] = {a.arm_id: a for a in EVALUATION_ARMS}


@dataclass
class ExternalAgentArtifact:
    """Import schema for real external autonomous coding agent outputs (never prompt-mocked)."""

    schema: str
    task_id: str
    agent_name: str
    agent_version: str
    model_id: str
    status: str  # "completed" | "not_executed" | "failed"
    candidate_cir: dict[str, Any] | None = None
    candidate_rust_files: dict[str, str] = field(default_factory=dict)
    call_count: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    wall_ms: int = 0
    cost_usd: float | None = None
    data_source_kind: str = "external_agent_import"

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "task_id": self.task_id,
            "agent_name": self.agent_name,
            "agent_version": self.agent_version,
            "model_id": self.model_id,
            "status": self.status,
            "candidate_cir": self.candidate_cir,
            "candidate_rust_files": dict(self.candidate_rust_files),
            "call_count": self.call_count,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "wall_ms": self.wall_ms,
            "cost_usd": self.cost_usd,
            "data_source_kind": self.data_source_kind,
        }


def import_external_agent_artifact(
    path: Path | str | None,
    *,
    task_id: str,
    agent_name: str = "unspecified_external_agent",
    model_id: str = "external",
) -> ExternalAgentArtifact:
    """Import a real external agent artifact, or return ``status='not_executed'`` when absent."""
    if path is None:
        return ExternalAgentArtifact(
            schema="concir-external-agent-artifact/1",
            task_id=task_id,
            agent_name=agent_name,
            agent_version="not_executed",
            model_id=model_id,
            status="not_executed",
        )
    p = Path(path).expanduser().resolve()
    if not p.is_file():
        return ExternalAgentArtifact(
            schema="concir-external-agent-artifact/1",
            task_id=task_id,
            agent_name=agent_name,
            agent_version="missing_artifact",
            model_id=model_id,
            status="not_executed",
        )
    raw = json.loads(p.read_text(encoding="utf-8"))
    if raw.get("schema") != "concir-external-agent-artifact/1":
        raise ValueError(f"unsupported external agent artifact schema: {raw.get('schema')!r}")
    if bool(raw.get("is_single_prompt_mock", False)):
        raise ValueError("refusing prompt-mocked external agent artifact; supply genuine agent execution or leave not_executed")
    raw_task_id = str(raw.get("task_id") or "").strip()
    if not raw_task_id:
        raise ValueError("external agent artifact missing required non-empty 'task_id'")
    if raw_task_id != str(task_id).strip():
        raise ValueError(f"external agent artifact task_id mismatch: {raw_task_id!r} != {task_id!r}")
    status = str(raw.get("status") or "").strip().lower()
    if status not in {"completed", "not_executed", "failed"}:
        raise ValueError(f"external agent artifact invalid status {raw.get('status')!r}")
    raw_agent_name = str(raw.get("agent_name") or "").strip()
    raw_agent_ver = str(raw.get("agent_version") or "").strip()
    raw_model_id = str(raw.get("model_id") or "").strip()
    raw_provenance = raw.get("provenance") or raw.get("source") or raw.get("run_id")
    raw_digest = str(raw.get("artifact_sha256") or raw.get("candidate_sha256") or "").strip()
    if status == "completed":
        if not raw_agent_name or not raw_agent_ver or not raw_model_id or not raw_provenance:
            raise ValueError("completed external agent artifact missing provenance metadata (agent_name, agent_version, model_id, provenance/run_id)")
        if not raw_digest:
            raise ValueError("completed external agent artifact missing content digest ('artifact_sha256'/'candidate_sha256')")
    candidate_cir = raw.get("candidate_cir")
    candidate_rust_files = dict(raw.get("candidate_rust_files") or {})
    has_cir = isinstance(candidate_cir, dict) and bool(candidate_cir.get("modules"))
    norm_keys = {str(k).replace("\\", "/").strip("/") for k in candidate_rust_files}
    has_cargo = any(k == "Cargo.toml" or k.endswith("/Cargo.toml") for k in norm_keys)
    has_rs = any(
        k.endswith(".rs") and bool(str(v).strip())
        for k, v in candidate_rust_files.items()
    )
    has_rust = has_cargo and has_rs
    if candidate_rust_files and not has_rust:
        raise ValueError("external agent candidate_rust_files must form a valid crate with Cargo.toml and at least one non-empty .rs file")
    if status == "completed" and not (has_cir or has_rust):
        raise ValueError("completed external agent artifact contains neither valid candidate_cir nor valid candidate_rust_files crate")
    return ExternalAgentArtifact(
        schema="concir-external-agent-artifact/1",
        task_id=raw_task_id,
        agent_name=raw_agent_name or agent_name,
        agent_version=raw_agent_ver or "unknown",
        model_id=raw_model_id or model_id,
        status=status,
        candidate_cir=candidate_cir,
        candidate_rust_files=candidate_rust_files,
        call_count=int(raw["call_count"]) if raw.get("call_count") is not None else 0,
        input_tokens=int(raw["input_tokens"]) if raw.get("input_tokens") is not None else None,
        output_tokens=int(raw["output_tokens"]) if raw.get("output_tokens") is not None else None,
        reasoning_tokens=int(raw["reasoning_tokens"]) if raw.get("reasoning_tokens") is not None else None,
        wall_ms=int(raw["wall_ms"]) if raw.get("wall_ms") is not None else 0,
        cost_usd=float(raw["cost_usd"]) if raw.get("cost_usd") is not None else None,
        data_source_kind="external_agent_import",
    )


def enumerate_experiment_matrix(
    *,
    catalog: dict[str, Any],
    models: list[str] | tuple[str, ...] = ("offline_scripted_fixture",),
    arms: list[str] | tuple[str, ...] | None = None,
    reps: int = 1,
    task_protocols: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Enumerate planned cells across benchmark catalog, models, arms, and reps."""
    if reps < 1:
        raise ValueError("reps must be >= 1")
    arm_list = [ARMS_BY_ID[a] for a in arms] if arms is not None else list(EVALUATION_ARMS)
    tasks = [t["task_id"] for t in (catalog.get("tasks") or [])]
    protocols = {str(k): dict(v) for k, v in (task_protocols or {}).items()}
    arm_budgets = {a.arm_id: dict(a.budget_policy) for a in arm_list}
    cells: list[dict[str, Any]] = []
    for task_id in tasks:
        proto = protocols.get(task_id) or {}
        for model_id in models:
            for arm in arm_list:
                for rep in range(reps):
                    cell = {
                        "catalog_id": catalog["catalog_id"],
                        "task_id": task_id,
                        "model_id": model_id,
                        "arm_id": arm.arm_id,
                        "rep": rep,
                        "post_hoc_evaluator_version": arm.post_hoc_evaluator_version,
                        "generation_feedback_channels": list(arm.generation_feedback_channels),
                        "budget_cap": dict(arm.budget_policy),
                        "status": "planned",
                    }
                    if proto.get("eval_spec_sha256"):
                        cell["eval_spec_sha256"] = str(proto["eval_spec_sha256"])
                    if proto.get("contract_sha256"):
                        cell["contract_sha256"] = str(proto["contract_sha256"])
                    cells.append(cell)
    return {
        "schema": "concir-experiment-matrix/1",
        "catalog_id": catalog["catalog_id"],
        "evaluator_version": EVALUATOR_VERSION,
        "planned_cells": len(cells),
        "arms": [a.as_dict() for a in arm_list],
        "arm_budgets": arm_budgets,
        "task_protocols": protocols,
        "cells": cells,
    }


_NON_EXECUTED_BOOTSTRAP_STATUSES = frozenset(
    {
        "not_executed",
        "skipped",
        "unexecuted",
        "evaluator_unavailable",
        "invalid_eval_config",
        "unknown",
        "error",
        "protocol_error",
        "tool_error",
    }
)


def _authoritative_budget_cap(
    arm_id: str,
    manifest: dict[str, Any] | None,
    record: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    """Return authoritative budget policy for an arm (manifest -> ARMS_BY_ID -> record fallback)."""
    if manifest is not None:
        arm_budgets = manifest.get("arm_budgets") or {}
        if arm_id in arm_budgets and isinstance(arm_budgets[arm_id], dict):
            return dict(arm_budgets[arm_id]), "manifest"
        for cell in manifest.get("cells") or []:
            if str(cell.get("arm_id") or "") == arm_id and isinstance(cell.get("budget_cap"), dict):
                return dict(cell["budget_cap"]), "manifest_cell"
    if arm_id in ARMS_BY_ID:
        return dict(ARMS_BY_ID[arm_id].budget_policy), "arm_registry"
    return dict(record.get("budget_cap") or {}), "record_unverified"


def _check_budget_violation(
    record: dict[str, Any],
    *,
    manifest: dict[str, Any] | None,
) -> str | None:
    arm = str(record.get("arm_id") or "")
    task = str(record.get("task_id") or "")
    auth_cap, src = _authoritative_budget_cap(arm, manifest, record)
    rep_cap = record.get("budget_cap") or {}
    cons = record.get("actual_consumption") or {}

    auth_max_calls = auth_cap.get("max_model_calls")
    if auth_max_calls is not None and src in {"manifest", "manifest_cell", "arm_registry"}:
        rep_max_calls = rep_cap.get("max_model_calls")
        if rep_max_calls is not None and float(rep_max_calls) > float(auth_max_calls):
            return (
                f"budget cap inflation in ({arm}, {task}): "
                f"self_reported_max_model_calls={rep_max_calls} > authoritative({src})={auth_max_calls}"
            )
    if auth_max_calls is not None and cons.get("calls") is not None:
        if float(cons["calls"]) > float(auth_max_calls):
            return (
                f"budget overspend in ({arm}, {task}): "
                f"calls={cons['calls']} > authoritative({src})={auth_max_calls}"
            )

    auth_max_tokens = auth_cap.get("max_tokens")
    if auth_max_tokens is not None:
        rep_max_tokens = rep_cap.get("max_tokens")
        if src in {"manifest", "manifest_cell", "arm_registry"} and rep_max_tokens is not None:
            if float(rep_max_tokens) > float(auth_max_tokens):
                return (
                    f"token budget cap inflation in ({arm}, {task}): "
                    f"self_reported_max_tokens={rep_max_tokens} > authoritative({src})={auth_max_tokens}"
                )
        total_toks = cons.get("total_tokens")
        if total_toks is None and (cons.get("input_tokens") is not None or cons.get("output_tokens") is not None):
            total_toks = float(cons.get("input_tokens") or 0) + float(cons.get("output_tokens") or 0)
        if total_toks is not None and float(total_toks) > float(auth_max_tokens):
            return (
                f"token budget overspend in ({arm}, {task}): "
                f"tokens={total_toks} > authoritative({src})={auth_max_tokens}"
            )
    return None


def validate_matrix_fairness(
    records: list[dict[str, Any]],
    *,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Enforce fairness & comparability invariants across arms (exact cell registration, contracts, eval_spec_sha256, execution, versions, authoritative budgets, sources)."""
    errors: list[str] = []
    warnings: list[str] = []

    if not records:
        errors.append("empty experiment records; cannot compare arms")

    evaluator_versions = {str(r.get("evaluator_version") or "") for r in records}
    tool_versions_by_arm: dict[str, set[str]] = {}
    benchmark_versions: set[str] = set()
    tasks_by_arm: dict[str, set[str]] = {}
    models_by_arm: dict[str, set[str]] = {}
    reps_by_arm: dict[str, set[int]] = {}
    sources_by_arm: dict[str, set[str]] = {}
    contracts_by_task: dict[str, set[str]] = {}
    eval_specs_by_task: dict[str, set[str]] = {}
    tasks_with_missing_contract: set[str] = set()
    legacy_missing_protocol_fields: list[dict[str, Any]] = []
    protocol_mismatches: list[str] = []
    invalid_eval_configs: list[str] = []
    budget_violations: list[str] = []
    seen_cells: set[tuple[str, str, str, int]] = set()
    observed_keys: set[tuple[str, str, str, int]] = set()
    unexecuted_arms: set[str] = set()
    non_evaluable_arms: set[str] = set()
    all_executed = bool(records)
    all_evaluable = bool(records)

    manifest_protocols = dict((manifest or {}).get("task_protocols") or {})

    for r in records:
        arm = str(r.get("arm_id") or "")
        task = str(r.get("task_id") or "")
        model = str(r.get("model_id") or "")
        rep = int(r.get("rep") or 0)
        cell_key = (arm, task, model, rep)
        if cell_key in seen_cells:
            errors.append(f"duplicate record for cell ({arm}, {task}, model={model}, rep={rep})")
        seen_cells.add(cell_key)
        observed_keys.add(cell_key)

        ev_status = str(r.get("evaluator_status") or "").strip().lower()
        if ev_status == "invalid_eval_config":
            msg = f"invalid_eval_config in ({arm}, {task}, model={model}, rep={rep})"
            invalid_eval_configs.append(msg)
            errors.append(msg)
            all_evaluable = False
            non_evaluable_arms.add(arm)
        elif ev_status in {"not_executed", "skipped", "unexecuted", ""}:
            all_executed = False
            all_evaluable = False
            unexecuted_arms.add(arm)
        else:
            models_by_arm.setdefault(arm, set()).add(model)
            reps_by_arm.setdefault(arm, set()).add(rep)
            sources_by_arm.setdefault(arm, set()).add(str(r.get("data_source_kind") or ""))
            if ev_status in _NON_EXECUTED_BOOTSTRAP_STATUSES or not bool(r.get("evaluable", True)):
                all_evaluable = False
                non_evaluable_arms.add(arm)

        tasks_by_arm.setdefault(arm, set()).add(task)
        tool_versions_by_arm.setdefault(arm, set()).add(str(r.get("tool_version") or ""))
        if r.get("benchmark_version"):
            benchmark_versions.add(str(r["benchmark_version"]))
        csha = str(r.get("contract_sha256") or "")
        if csha:
            contracts_by_task.setdefault(task, set()).add(csha)
        else:
            tasks_with_missing_contract.add(task)

        esha = str(r.get("eval_spec_sha256") or "")
        if esha:
            eval_specs_by_task.setdefault(task, set()).add(esha)
            bound_esha = str((manifest_protocols.get(task) or {}).get("eval_spec_sha256") or "")
            if bound_esha and esha != bound_esha:
                pm = f"eval_spec_sha256 mismatch vs manifest for ({arm}, {task}): record={esha[:12]} != manifest={bound_esha[:12]}"
                protocol_mismatches.append(pm)
                errors.append(pm)
        else:
            legacy_missing_protocol_fields.append(
                {"arm_id": arm, "task_id": task, "model_id": model, "rep": rep, "missing": "eval_spec_sha256"}
            )
            bound_esha = str((manifest_protocols.get(task) or {}).get("eval_spec_sha256") or "")
            if bound_esha:
                pm = f"missing eval_spec_sha256 for ({arm}, {task}) where manifest binds {bound_esha[:12]}"
                protocol_mismatches.append(pm)
                errors.append(pm)

        if "budget_cap" not in r or "actual_consumption" not in r:
            errors.append(f"record ({arm}, {task}) missing separate budget_cap/actual_consumption")
        else:
            b_err = _check_budget_violation(r, manifest=manifest)
            if b_err is not None:
                budget_violations.append(f"{b_err} (model={model}, rep={rep})")
                errors.append(f"{b_err} (model={model}, rep={rep})")

    if len(tasks_by_arm) < 2:
        errors.append(f"requires >= 2 distinct arms to compare (found {len(tasks_by_arm)})")

    if tasks_with_missing_contract and (manifest is not None or contracts_by_task):
        errors.append(f"missing contract_sha256 for task(s): {sorted(tasks_with_missing_contract)}")
    elif tasks_with_missing_contract:
        warnings.append(f"missing contract_sha256 for task(s): {sorted(tasks_with_missing_contract)}")
    all_contracts_bound = not bool(tasks_with_missing_contract)
    for t_id, shas in sorted(contracts_by_task.items()):
        if len(shas) > 1:
            errors.append(f"mismatched contract_sha256 across arms for task {t_id}")
    for t_id, shas in sorted(eval_specs_by_task.items()):
        if len(shas) > 1:
            pm = f"mismatched eval_spec_sha256 across arms for task {t_id}"
            protocol_mismatches.append(pm)
            errors.append(pm)
    if legacy_missing_protocol_fields:
        warnings.append(
            f"{len(legacy_missing_protocol_fields)} legacy record(s) missing eval_spec_sha256"
        )

    if len(evaluator_versions) > 1:
        errors.append(
            f"mismatched post-hoc evaluator versions cannot be merged: {sorted(evaluator_versions)}"
        )

    if len(benchmark_versions) > 1:
        errors.append(
            f"mismatched benchmark_version values cannot be merged: {sorted(benchmark_versions)}"
        )

    if len({frozenset(ts) for ts in tasks_by_arm.values()}) > 1:
        errors.append(
            f"mismatched task sets across arms cannot be merged without stratification: "
            f"{ {a: sorted(ts) for a, ts in tasks_by_arm.items()} }"
        )

    if len({frozenset(ms) for ms in models_by_arm.values()}) > 1:
        errors.append(
            f"mismatched model sets across arms: { {a: sorted(ms) for a, ms in models_by_arm.items()} }"
        )

    if len({frozenset(rs) for rs in reps_by_arm.values()}) > 1:
        errors.append(
            f"mismatched rep sets across arms: { {a: sorted(rs) for a, rs in reps_by_arm.items()} }"
        )

    distinct_tool_versions = {v for vs in tool_versions_by_arm.values() for v in vs if v}
    if len(distinct_tool_versions) > 1:
        errors.append(
            f"multiple tool versions present ({sorted(distinct_tool_versions)}); stratify by tool_version instead of pooling"
        )

    distinct_sources = {s for ss in sources_by_arm.values() for s in ss if s}
    if len(distinct_sources) > 1:
        errors.append(
            f"mixed data_source_kind values ({sorted(distinct_sources)}); report historical/fixture/live separately"
        )

    if not all_executed:
        if manifest is not None:
            errors.append(f"unexecuted cell(s) present for arm(s): {sorted(unexecuted_arms)}")
        else:
            warnings.append(f"unexecuted cell(s) present for arm(s): {sorted(unexecuted_arms)}")

    missing_cells: list[dict[str, Any]] = []
    extra_cells: list[dict[str, Any]] = []
    manifest_complete = bool(records) and not errors
    if manifest is not None:
        declared = list(manifest.get("cells") or [])
        declared_keys: set[tuple[str, str, str, int]] = set()
        for cell in declared:
            arm = str(cell.get("arm_id") or "")
            task = str(cell.get("task_id") or "")
            model = str(cell.get("model_id") or "")
            rep = int(cell.get("rep") or 0)
            k = (arm, task, model, rep)
            declared_keys.add(k)
            if k not in observed_keys:
                missing_cells.append({"arm_id": arm, "task_id": task, "model_id": model, "rep": rep})
        for arm, task, model, rep in sorted(observed_keys - declared_keys):
            extra_cells.append({"arm_id": arm, "task_id": task, "model_id": model, "rep": rep})
        if extra_cells:
            errors.append(f"{len(extra_cells)} unregistered extra cell(s) outside manifest")
        if missing_cells:
            errors.append(f"{len(missing_cells)} missing manifest cell(s)")
        manifest_complete = len(declared) > 0 and len(missing_cells) == 0 and len(extra_cells) == 0

    # Stratified subset discovery over executed & valid cells sharing identical (task, model, rep).
    executed_recs = [
        r for r in records
        if str(r.get("evaluator_status") or "").strip().lower() not in {"not_executed", "skipped", "unexecuted", ""}
    ]
    executed_arms = sorted({str(r.get("arm_id") or "") for r in executed_recs})
    stratified_subsets: list[dict[str, Any]] = []
    if len(executed_arms) >= 2:
        exec_keys_by_arm: dict[str, set[tuple[str, str, int]]] = {}
        for r in executed_recs:
            exec_keys_by_arm.setdefault(str(r.get("arm_id") or ""), set()).add(
                (str(r.get("task_id") or ""), str(r.get("model_id") or ""), int(r.get("rep") or 0))
            )
        common_tmr = set.intersection(*[exec_keys_by_arm[a] for a in executed_arms]) if executed_arms else set()
        if common_tmr:
            stratified_subsets.append(
                {
                    "arms": executed_arms,
                    "matched_task_model_rep_count": len(common_tmr),
                    "excluded_unexecuted_arms": sorted(unexecuted_arms),
                }
            )

    fair = not errors
    comparable = (
        fair
        and all_executed
        and all_contracts_bound
        and not protocol_mismatches
        and not invalid_eval_configs
        and not budget_violations
        and (manifest is None or manifest_complete)
    )
    return {
        "fair": fair,
        "comparable": comparable,
        "all_executed": all_executed,
        "all_contracts_bound": all_contracts_bound,
        "all_evaluable": all_evaluable,
        "manifest_complete": manifest_complete,
        "missing_cell_count": len(missing_cells),
        "missing_cells": missing_cells[:25],
        "extra_cell_count": len(extra_cells),
        "extra_cells": extra_cells[:25],
        "unexecuted_arms": sorted(unexecuted_arms),
        "non_evaluable_arms": sorted(non_evaluable_arms),
        "invalid_eval_configs": invalid_eval_configs,
        "protocol_mismatches": protocol_mismatches,
        "budget_violations": budget_violations,
        "legacy_missing_protocol_fields": legacy_missing_protocol_fields,
        "stratified_comparable_subsets": stratified_subsets,
        "arm_count": len(tasks_by_arm),
        "errors": errors,
        "warnings": warnings,
        "evaluator_versions": sorted(evaluator_versions),
        "tool_versions": sorted(distinct_tool_versions),
        "data_source_kinds": sorted(distinct_sources),
    }


def _pair_key(r: dict[str, Any]) -> tuple[str, str, int, str, str, str, str]:
    return (
        str(r.get("task_id") or ""),
        str(r.get("model_id") or ""),
        int(r.get("rep") or 0),
        str(r.get("evaluator_version") or ""),
        str(r.get("contract_sha256") or ""),
        str(r.get("eval_spec_sha256") or ""),
        str(r.get("data_source_kind") or ""),
    )


def paired_task_cluster_bootstrap(
    records_a: list[dict[str, Any]],
    records_b: list[dict[str, Any]],
    *,
    metric_key: str = "rf_all_contribution",
    iters: int = 5000,
    seed: int = 7,
    manifest: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Order-independent clustered paired bootstrap with strict duplicate-key, protocol, and authoritative budget validation."""
    # Step 1: Reject invalid_eval_config and duplicate cell keys across ALL records BEFORE building maps.
    invalid_records: list[str] = []
    seen_cells: dict[tuple[str, str, str, int], int] = {}
    dup_cells: set[tuple[str, str, str, int]] = set()
    for side, recs in (("A", records_a), ("B", records_b)):
        for r in recs:
            arm = str(r.get("arm_id") or side)
            task = str(r.get("task_id") or "")
            model = str(r.get("model_id") or "")
            rep = int(r.get("rep") or 0)
            st = str(r.get("evaluator_status") or "").strip().lower()
            if st == "invalid_eval_config":
                invalid_records.append(f"({arm}, {task}, model={model}, rep={rep})")
            ck = (arm, task, model, rep)
            seen_cells[ck] = seen_cells.get(ck, 0) + 1
            if seen_cells[ck] > 1:
                dup_cells.add(ck)

    if invalid_records:
        raise ValueError(
            f"cannot run bootstrap on invalid_eval_config record(s): {sorted(invalid_records)}"
        )
    if dup_cells:
        raise ValueError(
            f"duplicate cell key(s) detected in bootstrap input: {sorted(dup_cells)}"
        )

    manifest_protocols = dict((manifest or {}).get("task_protocols") or {})
    excluded_budget_violations: list[str] = []
    excluded_protocol_mismatch: list[str] = []

    map_a: dict[tuple[str, str, int, str, str, str, str], float] = {}
    map_b: dict[tuple[str, str, int, str, str, str, str], float] = {}
    tmr_esha_a: dict[tuple[str, str, int], set[str]] = {}
    tmr_esha_b: dict[tuple[str, str, int], set[str]] = {}

    for side, recs, target_map, esha_map in (
        ("A", records_a, map_a, tmr_esha_a),
        ("B", records_b, map_b, tmr_esha_b),
    ):
        for r in recs:
            val = r.get(metric_key)
            st = str(r.get("evaluator_status") or "").strip().lower()
            if val is None or st in _NON_EXECUTED_BOOTSTRAP_STATUSES:
                continue
            b_err = _check_budget_violation(r, manifest=manifest)
            if b_err is not None:
                excluded_budget_violations.append(f"{side}:{b_err}")
                continue
            task = str(r.get("task_id") or "")
            model = str(r.get("model_id") or "")
            rep = int(r.get("rep") or 0)
            esha = str(r.get("eval_spec_sha256") or "")
            bound_esha = str((manifest_protocols.get(task) or {}).get("eval_spec_sha256") or "")
            if bound_esha and esha != bound_esha:
                excluded_protocol_mismatch.append(
                    f"{side}:({task}, model={model}, rep={rep}) eval_spec_sha256={esha[:12]} != manifest={bound_esha[:12]}"
                )
                continue
            pk = _pair_key(r)
            target_map[pk] = float(val)
            esha_map.setdefault((task, model, rep), set()).add(esha)

    for tmr in sorted(set(tmr_esha_a.keys()) & set(tmr_esha_b.keys())):
        if tmr_esha_a[tmr] != tmr_esha_b[tmr]:
            excluded_protocol_mismatch.append(
                f"mismatch_between_arms:{tmr} A={sorted(tmr_esha_a[tmr])} B={sorted(tmr_esha_b[tmr])}"
            )

    matched_keys = sorted(set(map_a.keys()) & set(map_b.keys()))
    if not matched_keys:
        return {
            "n_valid_pairs": 0,
            "n_task_clusters": 0,
            "estimable": False,
            "inferential_valid": False,
            "mean_delta": None,
            "ci95": None,
            "ci_low": None,
            "ci_high": None,
            "excludes_zero": False,
            "excluded_reason": "zero_exact_key_matches",
            "excluded_budget_violations": sorted(excluded_budget_violations),
            "excluded_protocol_mismatch": sorted(excluded_protocol_mismatch),
        }

    # Block inferential statistics if any matched pair comes from scripted/fixture/mock demos.
    sources = {k[6].lower() for k in matched_keys if k[6]}
    is_scripted_demo = any(
        tok in s for s in sources for tok in ("scripted", "fixture", "mock")
    )

    deltas_by_task: dict[str, list[float]] = {}
    for k in matched_keys:
        deltas_by_task.setdefault(k[0], []).append(map_b[k] - map_a[k])

    common_tasks = sorted(deltas_by_task.keys())
    n_clusters = len(common_tasks)
    task_deltas = [sum(deltas_by_task[t]) / len(deltas_by_task[t]) for t in common_tasks]
    mean = sum(task_deltas) / n_clusters

    common_meta = {
        "excluded_budget_violations": sorted(excluded_budget_violations),
        "excluded_protocol_mismatch": sorted(excluded_protocol_mismatch),
    }

    if is_scripted_demo:
        return {
            "n_valid_pairs": len(matched_keys),
            "n_task_clusters": n_clusters,
            "estimable": True,
            "inferential_valid": False,
            "mean_delta": round(mean, 4),
            "ci95": None,
            "ci_low": None,
            "ci_high": None,
            "excludes_zero": False,
            "note": "scripted/fixture demo data: descriptive mean_delta only; inferential CI disabled",
            **common_meta,
        }

    if n_clusters == 1:
        return {
            "n_valid_pairs": len(matched_keys),
            "n_task_clusters": 1,
            "estimable": True,
            "inferential_valid": False,
            "mean_delta": round(mean, 4),
            "ci95": None,
            "ci_low": None,
            "ci_high": None,
            "excludes_zero": False,
            "note": "descriptive single-task delta only; >= 2 independent task clusters required for bootstrap CI",
            **common_meta,
        }

    rng = random.Random(seed)
    samples = sorted(
        sum(task_deltas[rng.randrange(n_clusters)] for _ in range(n_clusters)) / n_clusters
        for _ in range(iters)
    )
    lo = samples[int(0.025 * iters)]
    hi = samples[int(0.975 * iters)]
    return {
        "n_valid_pairs": len(matched_keys),
        "n_task_clusters": n_clusters,
        "estimable": True,
        "inferential_valid": True,
        "mean_delta": round(mean, 4),
        "ci95": [round(lo, 4), round(hi, 4)],
        "ci_low": round(lo, 4),
        "ci_high": round(hi, 4),
        "excludes_zero": (lo > 0.0) or (hi < 0.0),
        **common_meta,
    }
