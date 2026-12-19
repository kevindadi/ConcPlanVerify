"""v7 NL-Only Verified Plan Mode (`NL -> IntentContract -> SCIR + UniPN Proof -> plan.md`)."""

from .diff import RequirementDiff, diff_intent_contracts
from .models import (
    AssumptionItem,
    GoalItem,
    IntentContract,
    PlanBundle,
    ProofSummary,
    ScopeSpec,
    SubtaskSpec,
    compute_bundle_hash,
    compute_plan_hash,
    migrate_legacy_plan_bundle,
)
from .validator import render_fallback_plan_markdown, validate_plan_markdown
from .workflow import approve_plan, create_plan, reverify_plan_bundle, revise_plan

__all__ = [
    "AssumptionItem",
    "GoalItem",
    "IntentContract",
    "PlanBundle",
    "ProofSummary",
    "RequirementDiff",
    "ScopeSpec",
    "SubtaskSpec",
    "approve_plan",
    "compute_bundle_hash",
    "compute_plan_hash",
    "create_plan",
    "diff_intent_contracts",
    "migrate_legacy_plan_bundle",
    "render_fallback_plan_markdown",
    "reverify_plan_bundle",
    "revise_plan",
    "validate_plan_markdown",
]
