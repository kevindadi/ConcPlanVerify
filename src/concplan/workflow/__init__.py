"""Resilient dual-track FSM workflow engine (Track A Code-First & Track B Plan-First)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .build_stage import build_approved_plan, run_e2e_pipeline
from .code_first import CodeFirstResult, resume_code_first_workflow, run_code_first_workflow
from .fill_prompts import build_hole_fill_prompt, build_hole_repair_prompt, parse_hole_reply
from .guards import (
    AntiOscillationGuard,
    BudgetGuard,
    BudgetStatus,
    CandidateScore,
    CheckpointUpdate,
    MonotonicBestCheckpoint,
    OscillationCheck,
    PreservationCheck,
    RequirementPreservationGuard,
    canonical_crate_hash,
    canonical_json_hash,
)
from .ledger import Checkpoint, LedgerEntry, RunLedger, WorkflowState, atomic_write_json
from .manifest import CLAUSE_RE, E2EResult, EscalationEvent, build_traceability_manifest
from .plan_first import (
    PlanFirstResult,
    build_plan_workflow,
    resume_plan_workflow,
    revise_plan_workflow,
    run_plan_workflow,
)
from .router import FAILURE_CATEGORIES, Diagnosis, DiagnosticRouter


_CODE_FIRST_RESUME_KEYS = frozenset({
    "engine",
    "patch_provider",
    "solver",
    "require_init",
    "max_rounds",
})
_PLAN_FIRST_RESUME_KEYS = frozenset({
    "approve",
    "client",
    "engine",
    "llm_client",
    "model_config",
    "intent_provider",
    "scir_provider",
    "repair_provider",
    "blueprint_provider",
    "hole_provider",
    "static_verifier",
    "solver",
    "require_init",
    "taskwise",
})


def resume_workflow(run_dir: Path | str, **kwargs: Any) -> CodeFirstResult | PlanFirstResult:
    """Resume any persisted Track A or Track B workflow from ``run_dir/state.json``."""
    ledger = RunLedger.load(run_dir)
    if ledger.checkpoint.track == "code_first":
        cf_kwargs = {k: v for k, v in kwargs.items() if k in _CODE_FIRST_RESUME_KEYS}
        return resume_code_first_workflow(run_dir, **cf_kwargs)
    pf_kwargs = {
        k: v
        for k, v in kwargs.items()
        if k in _PLAN_FIRST_RESUME_KEYS and (k not in ("solver", "require_init") or v is not None)
    }
    return resume_plan_workflow(run_dir, **pf_kwargs)


__all__ = [
    "AntiOscillationGuard",
    "BudgetGuard",
    "BudgetStatus",
    "CLAUSE_RE",
    "CandidateScore",
    "Checkpoint",
    "CheckpointUpdate",
    "CodeFirstResult",
    "Diagnosis",
    "DiagnosticRouter",
    "E2EResult",
    "EscalationEvent",
    "FAILURE_CATEGORIES",
    "LedgerEntry",
    "MonotonicBestCheckpoint",
    "OscillationCheck",
    "PlanFirstResult",
    "PreservationCheck",
    "RequirementPreservationGuard",
    "RunLedger",
    "WorkflowState",
    "atomic_write_json",
    "build_approved_plan",
    "build_hole_fill_prompt",
    "build_hole_repair_prompt",
    "build_plan_workflow",
    "build_traceability_manifest",
    "canonical_crate_hash",
    "canonical_json_hash",
    "parse_hole_reply",
    "resume_code_first_workflow",
    "resume_plan_workflow",
    "resume_workflow",
    "revise_plan_workflow",
    "run_code_first_workflow",
    "run_e2e_pipeline",
    "run_plan_workflow",
]
