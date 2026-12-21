"""Track B (Plan-First) FSM workflow wrapping Plan -> Approve -> Anchor Build + Unified MIR/SMT."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..code_verify.static_verify import (
    AstHolePurityPlugin,
    CompositeStaticVerifier,
    O3DataGuardPlugin,
    SpnMirRefinementPlugin,
)
from ..core.concir_client import ConcirClient
from ..core.engine import ConcVerifyEngine, EngineResult, Verdict
from ..core.llm import LlmClient
from ..core.models import ModelConfig
from ..core.providers import CandidateProvider
from ..core.toolchain import find_concverify
from ..pipeline.e2e import build_approved_plan
from ..pipeline.manifest import E2EResult
from ..planning import PlanBundle, approve_plan, create_plan, revise_plan
from .guards import RequirementPreservationGuard, canonical_json_hash
from .ledger import RunLedger, WorkflowState
from .router import Diagnosis, DiagnosticRouter


def _ensure_client(
    client: ConcirClient | None,
    engine: ConcVerifyEngine | None,
    workdir: Path,
) -> ConcirClient:
    if client is not None:
        return client
    binary = (engine.binary if engine is not None else None) or find_concverify()
    if binary is None:
        raise FileNotFoundError("concverify binary not found; build backends/concverify or set CONCVERIFY_BIN")
    return ConcirClient(binary, workdir=workdir / "concverify-calls", timeout=engine.timeout if engine else 120.0)


@dataclass
class PlanFirstResult:
    """Structured outcome of Track B (Plan-First) workflow stages with persisted ledger state."""

    status: str  # waiting_approval | verified | failed | unknown | needs_plan_reapproval
    run_dir: str
    state: str
    plan_bundle: PlanBundle | None = None
    build_result: E2EResult | None = None
    diagnosis: Diagnosis | None = None
    ledger_path: str | None = None
    state_path: str | None = None
    resumed_from: str | None = None
    skipped_stages: list[str] = field(default_factory=list)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "track": "plan_first",
            "status": self.status,
            "state": self.state,
            "run_dir": self.run_dir,
            "plan_dir": self.plan_bundle.out_dir if self.plan_bundle else None,
            "plan_hash": self.plan_bundle.plan_hash if self.plan_bundle else None,
            "approved": self.plan_bundle.approved if self.plan_bundle else None,
            "build_result": self.build_result.as_dict() if self.build_result else None,
            "diagnosis": self.diagnosis.as_dict() if self.diagnosis else None,
            "ledger_path": self.ledger_path,
            "state_path": self.state_path,
            "resumed_from": self.resumed_from,
            "skipped_stages": list(self.skipped_stages),
            "error": self.error,
        }


def run_plan_workflow(
    nl_spec: str,
    *,
    out_dir: Path | str,
    client: ConcirClient | None = None,
    engine: ConcVerifyEngine | None = None,
    llm_client: LlmClient | None = None,
    model_config: ModelConfig | None = None,
    intent_provider: CandidateProvider | None = None,
    scir_provider: CandidateProvider | None = None,
    repair_provider: CandidateProvider | None = None,
    blueprint_provider: CandidateProvider | None = None,
    max_intent_rounds: int = 3,
    max_scir_rounds: int = 4,
    no_por: bool = False,
    enable_deterministic_repair: bool = True,
    approve: bool = False,
    unattended: bool = False,
    ledger: RunLedger | None = None,
) -> PlanFirstResult:
    """Run Track B Stage 0-2 (`NL -> IntentContract -> SCIR Proof -> plan.md`) with ledger persistence."""
    run_root = Path(out_dir).expanduser().resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    plan_dir = run_root / "plan"
    nl_hash = canonical_json_hash({"nl_spec": nl_spec})

    active_ledger = ledger or RunLedger(
        run_root,
        track="plan_first",
        config={
            "no_por": bool(no_por),
            "max_intent_rounds": int(max_intent_rounds),
            "max_scir_rounds": int(max_scir_rounds),
        },
    )
    active_ledger.checkpoint.artifacts["nl_spec"] = nl_spec
    active_ledger.save_checkpoint()

    resolved_client = _ensure_client(client, engine, run_root)
    t0 = time.monotonic()
    active_ledger.record_transition(
        state=WorkflowState.INTENT_SYNTHESIS,
        input_hash=nl_hash,
        verdict="IN_PROGRESS",
        detail={"plan_dir": str(plan_dir)},
    )

    bundle = create_plan(
        nl_spec,
        client=resolved_client,
        out_dir=plan_dir,
        llm_client=llm_client,
        model_config=model_config,
        intent_provider=intent_provider,
        scir_provider=scir_provider,
        repair_provider=repair_provider,
        blueprint_provider=blueprint_provider,
        max_intent_rounds=max_intent_rounds,
        max_scir_rounds=max_scir_rounds,
        no_por=no_por,
        enable_deterministic_repair=enable_deterministic_repair,
        approve=approve,
        unattended=unattended,
    )
    wall_ms = int((time.monotonic() - t0) * 1000)
    proof_ok = bool(bundle.proof_summary.complete and str(bundle.proof_summary.status).upper() == "PASS")
    verdict = Verdict.PASS.value if proof_ok else Verdict.FAIL.value

    active_ledger.record_transition(
        state=WorkflowState.MODEL_VERIFY,
        input_hash=bundle.plan_hash,
        verdict=verdict,
        diagnosis_category="none" if proof_ok else "protocol_or_refinement_fail",
        next_action="wait_approval" if proof_ok else "revise_plan",
        wall_ms=wall_ms,
        detail=bundle.proof_summary.as_dict(),
        artifacts_update={
            "plan_dir": str(plan_dir),
            "plan_bundle_path": bundle.plan_bundle_path,
            "plan_md_path": bundle.plan_md_path,
            "plan_hash": bundle.plan_hash,
            "approved": bool(bundle.approved),
        },
        increment_stage="plan",
    )

    if not proof_ok:
        active_ledger.record_transition(
            state=WorkflowState.FAILED,
            input_hash=bundle.plan_hash,
            verdict=Verdict.FAIL.value,
            diagnosis_category="protocol_or_refinement_fail",
            next_action="protocol_redesign",
        )
        return PlanFirstResult(
            status="failed",
            run_dir=str(run_root),
            state=WorkflowState.FAILED.value,
            plan_bundle=bundle,
            ledger_path=str(active_ledger.ledger_path),
            state_path=str(active_ledger.state_path),
            error=f"model verification did not reach complete PASS (status={bundle.proof_summary.status})",
        )

    active_ledger.record_transition(
        state=WorkflowState.WAITING_APPROVAL,
        input_hash=bundle.plan_hash,
        verdict=Verdict.PASS.value,
        diagnosis_category="none",
        next_action="approve_and_build" if not bundle.approved else "build",
        artifacts_update={"approved": bool(bundle.approved)},
    )
    return PlanFirstResult(
        status="waiting_approval",
        run_dir=str(run_root),
        state=WorkflowState.WAITING_APPROVAL.value,
        plan_bundle=bundle,
        ledger_path=str(active_ledger.ledger_path),
        state_path=str(active_ledger.state_path),
    )


def revise_plan_workflow(
    run_or_plan_dir: Path | str,
    feedback: str,
    *,
    out_dir: Path | str | None = None,
    client: ConcirClient | None = None,
    engine: ConcVerifyEngine | None = None,
    llm_client: LlmClient | None = None,
    model_config: ModelConfig | None = None,
    intent_provider: CandidateProvider | None = None,
    scir_provider: CandidateProvider | None = None,
    repair_provider: CandidateProvider | None = None,
    blueprint_provider: CandidateProvider | None = None,
    max_intent_rounds: int = 3,
    max_scir_rounds: int = 4,
    no_por: bool = False,
    approve: bool = False,
    allow_requirement_change: bool = True,
) -> PlanFirstResult:
    """Revise an existing Track B plan with natural-language feedback and persist checkpoint."""
    src = Path(run_or_plan_dir).expanduser().resolve()
    ledger: RunLedger | None = None
    if (src / "state.json").is_file():
        ledger = RunLedger.load(src)
        plan_dir_str = ledger.checkpoint.artifacts.get("plan_dir") or str(src / "plan")
        plan_target = Path(plan_dir_str)
        run_root = Path(out_dir).expanduser().resolve() if out_dir else src
    else:
        plan_target = src
        run_root = Path(out_dir).expanduser().resolve() if out_dir else (src.parent if src.is_file() else src)
        ledger = RunLedger(run_root, track="plan_first")

    prev_bundle = PlanBundle.load(plan_target)
    resolved_client = _ensure_client(client, engine, run_root)
    t0 = time.monotonic()
    revised = revise_plan(
        prev_bundle,
        feedback,
        client=resolved_client,
        out_dir=run_root / "plan",
        llm_client=llm_client,
        model_config=model_config,
        intent_provider=intent_provider,
        scir_provider=scir_provider,
        repair_provider=repair_provider,
        blueprint_provider=blueprint_provider,
        max_intent_rounds=max_intent_rounds,
        max_scir_rounds=max_scir_rounds,
        no_por=no_por,
        approve=approve,
        allow_requirement_change=allow_requirement_change,
    )
    wall_ms = int((time.monotonic() - t0) * 1000)
    pres = RequirementPreservationGuard.check(
        prev_bundle.contract,
        revised.contract,
        baseline_intent=prev_bundle.intent,
        candidate_intent=revised.intent,
    )
    proof_ok = bool(revised.proof_summary.complete and str(revised.proof_summary.status).upper() == "PASS")
    next_state = WorkflowState.WAITING_APPROVAL if proof_ok else WorkflowState.FAILED
    ledger.record_transition(
        state=next_state,
        input_hash=revised.plan_hash,
        verdict=Verdict.PASS.value if proof_ok else Verdict.FAIL.value,
        diagnosis_category="none" if proof_ok else "protocol_or_refinement_fail",
        next_action="approve_and_build" if proof_ok else "revise_plan",
        wall_ms=wall_ms,
        detail={
            "feedback": feedback,
            "requirements_preserved": pres.preserved,
            "diff_reasons": pres.reasons,
        },
        artifacts_update={
            "plan_dir": revised.out_dir,
            "plan_bundle_path": revised.plan_bundle_path,
            "plan_md_path": revised.plan_md_path,
            "plan_hash": revised.plan_hash,
            "approved": bool(revised.approved),
        },
        increment_stage="revise",
    )
    return PlanFirstResult(
        status="waiting_approval" if proof_ok else "failed",
        run_dir=str(run_root),
        state=next_state.value,
        plan_bundle=revised,
        ledger_path=str(ledger.ledger_path),
        state_path=str(ledger.state_path),
        error=None if proof_ok else f"revised plan proof status={revised.proof_summary.status}",
    )


def build_plan_workflow(
    run_or_plan_dir: Path | str,
    *,
    out_dir: Path | str | None = None,
    client: ConcirClient | None = None,
    engine: ConcVerifyEngine | None = None,
    llm_client: LlmClient | None = None,
    model_config: ModelConfig | None = None,
    hole_provider: CandidateProvider | None = None,
    static_verifier: CompositeStaticVerifier | None = None,
    max_hole_rounds: int = 3,
    max_escalations: int = 1,
    require_approval: bool = True,
    approve: bool = False,
    auto_escalate_replan: bool = False,
    modular_refinement: bool = False,
    focus_modules: list[str] | None = None,
    taskwise: bool | None = None,
    solver: str = "auto",
    require_init: bool = False,
    ledger: RunLedger | None = None,
) -> PlanFirstResult:
    """Execute Track B Stage 3-4 (Anchor Codegen -> Stepwise Fill -> Unified MIR/SMT) with ledger persistence."""
    src = Path(run_or_plan_dir).expanduser().resolve()
    active_ledger = ledger
    if active_ledger is None and (src / "state.json").is_file():
        active_ledger = RunLedger.load(src)
    if active_ledger is not None and active_ledger.checkpoint.artifacts.get("plan_dir"):
        plan_target = Path(active_ledger.checkpoint.artifacts["plan_dir"])
        run_root = Path(out_dir).expanduser().resolve() if out_dir else active_ledger.run_dir
    elif (src / "plan" / "plan_bundle.json").is_file():
        plan_target = src / "plan"
        run_root = Path(out_dir).expanduser().resolve() if out_dir else src
        active_ledger = active_ledger or RunLedger(run_root, track="plan_first")
    else:
        plan_target = src
        run_root = Path(out_dir).expanduser().resolve() if out_dir else (src.parent if src.is_file() else src)
        active_ledger = active_ledger or RunLedger(run_root, track="plan_first")

    bundle = PlanBundle.load(plan_target)
    if approve and not bundle.approved:
        bundle = approve_plan(bundle)
    if require_approval and not bundle.approved:
        active_ledger.record_transition(
            state=WorkflowState.WAITING_APPROVAL,
            input_hash=bundle.plan_hash,
            verdict="WAITING",
            next_action="approve_and_build",
            artifacts_update={"plan_dir": bundle.out_dir, "approved": False},
        )
        return PlanFirstResult(
            status="waiting_approval",
            run_dir=str(run_root),
            state=WorkflowState.WAITING_APPROVAL.value,
            plan_bundle=bundle,
            ledger_path=str(active_ledger.ledger_path),
            state_path=str(active_ledger.state_path),
            error="plan is not yet approved; pass approve=True after reviewing plan.md",
        )

    resolved_client = _ensure_client(client, engine, run_root)
    verifier = static_verifier or CompositeStaticVerifier([
        AstHolePurityPlugin(),
        O3DataGuardPlugin(),
        SpnMirRefinementPlugin(
            client=resolved_client,
            spn_binary=engine.mir_binary if engine else None,
            modular=modular_refinement,
            focus_modules=focus_modules,
            solver=solver,
            require_init=require_init,
        ),
    ])

    active_ledger.record_transition(
        state=WorkflowState.CODEGEN,
        input_hash=bundle.plan_hash,
        verdict="IN_PROGRESS",
        artifacts_update={"plan_dir": bundle.out_dir, "approved": True},
    )

    t0 = time.monotonic()
    build_res = build_approved_plan(
        bundle,
        client=resolved_client,
        out_dir=run_root / "build",
        llm_client=llm_client,
        model_config=model_config,
        hole_provider=hole_provider,
        static_verifier=verifier,
        max_hole_rounds=max_hole_rounds,
        max_escalations=max_escalations,
        require_approval=require_approval,
        approve=False,
        auto_escalate_replan=auto_escalate_replan,
        modular_refinement=modular_refinement,
        focus_modules=focus_modules,
        codegen_mode="anchor",
        taskwise=taskwise,
    )
    wall_ms = int((time.monotonic() - t0) * 1000)

    # Diagnose final verification report
    sr = build_res.static_report or {}
    sr_meta = sr.get("metadata") if isinstance(sr.get("metadata"), dict) else {}
    verdict_val = (
        Verdict.PASS
        if build_res.status in ("verified", "verified_static_only")
        else (Verdict.UNKNOWN if build_res.status == "unknown" else Verdict.FAIL)
    )
    synth_payload: dict[str, Any] = {
        "verdict": verdict_val.value,
        "complete": build_res.status in ("verified", "verified_static_only"),
        "facts": sr_meta.get("facts"),
        "domain": sr_meta.get("domain") or [],
        "simulation": sr_meta.get("simulation"),
        "protocol": sr_meta.get("protocol") or build_res.model_report,
        "init_status": sr_meta.get("init_status"),
        "reason": build_res.error,
    }
    diag = DiagnosticRouter.classify(
        EngineResult.from_payload(command="verify-refinement", payload=synth_payload, wall_ms=wall_ms)
    )

    if build_res.status in ("verified", "verified_static_only"):
        final_state = WorkflowState.VERIFIED
        status = "verified"
    elif build_res.status == "needs_plan_reapproval":
        final_state = WorkflowState.WAITING_APPROVAL
        status = "needs_plan_reapproval"
    elif build_res.status == "unknown":
        final_state = WorkflowState.HALTED_UNKNOWN
        status = "unknown"
    else:
        final_state = WorkflowState.FAILED
        status = "failed"

    active_ledger.record_transition(
        state=final_state,
        input_hash=bundle.plan_hash,
        verdict=verdict_val.value,
        diagnosis_category=diag.category,
        next_action=diag.next_action,
        wall_ms=wall_ms,
        detail={"build_status": build_res.status, "filled_dir": build_res.filled_dir},
        artifacts_update={
            "build_dir": build_res.out_dir,
            "skeleton_dir": build_res.skeleton_dir,
            "filled_dir": build_res.filled_dir,
        },
        last_diagnosis=diag.as_dict(),
        increment_stage="build",
    )
    return PlanFirstResult(
        status=status,
        run_dir=str(run_root),
        state=final_state.value,
        plan_bundle=bundle,
        build_result=build_res,
        diagnosis=diag,
        ledger_path=str(active_ledger.ledger_path),
        state_path=str(active_ledger.state_path),
        error=build_res.error,
    )


def resume_plan_workflow(
    run_dir: Path | str,
    *,
    approve: bool = False,
    client: ConcirClient | None = None,
    engine: ConcVerifyEngine | None = None,
    llm_client: LlmClient | None = None,
    model_config: ModelConfig | None = None,
    intent_provider: CandidateProvider | None = None,
    scir_provider: CandidateProvider | None = None,
    repair_provider: CandidateProvider | None = None,
    blueprint_provider: CandidateProvider | None = None,
    hole_provider: CandidateProvider | None = None,
    static_verifier: CompositeStaticVerifier | None = None,
    solver: str = "auto",
    require_init: bool = False,
    taskwise: bool | None = None,
) -> PlanFirstResult:
    """Resume a paused/crashed Track B workflow from ``run_dir/state.json`` without re-running completed stages."""
    ledger = RunLedger.load(run_dir)
    cp = ledger.checkpoint
    resumed_state = cp.state

    if resumed_state == WorkflowState.VERIFIED.value:
        plan_dir = cp.artifacts.get("plan_dir")
        bundle = PlanBundle.load(plan_dir) if plan_dir and Path(plan_dir).exists() else None
        return PlanFirstResult(
            status="verified",
            run_dir=str(ledger.run_dir),
            state=WorkflowState.VERIFIED.value,
            plan_bundle=bundle,
            ledger_path=str(ledger.ledger_path),
            state_path=str(ledger.state_path),
            resumed_from=resumed_state,
            skipped_stages=["intent_synthesis", "model_verify", "codegen", "hole_fill", "code_verify"],
        )

    plan_dir = cp.artifacts.get("plan_dir")
    has_completed_plan = bool(plan_dir and Path(plan_dir).is_dir() and (Path(plan_dir) / "plan_bundle.json").is_file())
    if has_completed_plan and resumed_state in (
        WorkflowState.WAITING_APPROVAL.value,
        WorkflowState.CODEGEN.value,
        WorkflowState.HOLE_FILL.value,
        WorkflowState.CODE_VERIFY.value,
        WorkflowState.CODE_REPAIR.value,
    ):
        res = build_plan_workflow(
            ledger.run_dir,
            client=client,
            engine=engine,
            llm_client=llm_client,
            model_config=model_config,
            hole_provider=hole_provider,
            static_verifier=static_verifier,
            approve=approve,
            solver=solver,
            require_init=require_init,
            taskwise=taskwise,
            ledger=ledger,
        )
        res.resumed_from = resumed_state
        res.skipped_stages = ["intent_synthesis", "model_verify"]
        return res

    nl_spec = cp.artifacts.get("nl_spec")
    if not nl_spec:
        raise ValueError(f"cannot resume plan_first run in {ledger.run_dir}: missing nl_spec and plan_dir")
    res = run_plan_workflow(
        str(nl_spec),
        out_dir=ledger.run_dir,
        client=client,
        engine=engine,
        llm_client=llm_client,
        model_config=model_config,
        intent_provider=intent_provider,
        scir_provider=scir_provider,
        repair_provider=repair_provider,
        blueprint_provider=blueprint_provider,
        approve=approve,
        ledger=ledger,
    )
    res.resumed_from = resumed_state
    return res


__all__ = [
    "PlanFirstResult",
    "build_plan_workflow",
    "resume_plan_workflow",
    "revise_plan_workflow",
    "run_plan_workflow",
]
