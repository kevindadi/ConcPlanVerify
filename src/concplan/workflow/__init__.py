"""Resilient dual-track FSM workflow engine (Track A Code-First & Track B Plan-First)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .code_first import CodeFirstResult, resume_code_first_workflow, run_code_first_workflow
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
from .plan_first import (
    PlanFirstResult,
    build_plan_workflow,
    resume_plan_workflow,
    revise_plan_workflow,
    run_plan_workflow,
)
from .router import FAILURE_CATEGORIES, Diagnosis, DiagnosticRouter


def resume_workflow(run_dir: Path | str, **kwargs: Any) -> CodeFirstResult | PlanFirstResult:
    """Resume any persisted Track A or Track B workflow from ``run_dir/state.json``."""
    ledger = RunLedger.load(run_dir)
    if ledger.checkpoint.track == "code_first":
        return resume_code_first_workflow(run_dir, **kwargs)
    return resume_plan_workflow(run_dir, **kwargs)


__all__ = [
    "AntiOscillationGuard",
    "BudgetGuard",
    "BudgetStatus",
    "CandidateScore",
    "Checkpoint",
    "CheckpointUpdate",
    "CodeFirstResult",
    "Diagnosis",
    "DiagnosticRouter",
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
    "build_plan_workflow",
    "canonical_crate_hash",
    "canonical_json_hash",
    "resume_code_first_workflow",
    "resume_plan_workflow",
    "resume_workflow",
    "revise_plan_workflow",
    "run_code_first_workflow",
    "run_plan_workflow",
]
