"""End-to-end verification pipeline (v8 NL-Only Verified Plan Mode + Loops A, B, and C)."""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path
from typing import Any, Callable

from ..code_verify.conformance import (
    codegen as default_codegen,
    collect_traces,
    conform_all,
    fn_holes_of,
    holes_of,
    type_holes_of,
)
from ..code_verify.static_verify import (
    AstHolePurityPlugin,
    CompositeStaticVerifier,
    O3DataGuardPlugin,
    SpnMirRefinementPlugin,
    StaticVerificationReport,
    augment_codegen_map_with_hole_ranges,
    fill_holes_marked,
)
from ..core.concir_client import ConcirClient
from ..core.json_utils import exclusive_run_dir, extract_json, write_json
from ..core.llm import LlmClient, create_llm_client, default_base_url
from ..core.llm_trace import LlmTraceRecorder
from ..core.models import ModelConfig
from ..core.prompts import (
    anchor_synthesis_system_prompt,
    build_check_feedback,
    build_explore_feedback,
    hole_user_prompt_builder,
    render_feedback,
)
from ..core.providers import CandidateProvider, CandidateRequest, LlmCandidateProvider
from ..formalize import explain_contract_data
from ..model_verify.runner import verify_model_candidate
from ..model_verify.triage import triage_verification_failure, try_deterministic_lock_repair
from ..planning import PlanBundle, SubtaskSpec, approve_plan, create_plan, revise_plan
from .fill_prompts import build_hole_fill_prompt, build_hole_repair_prompt, parse_hole_reply
from .manifest import E2EResult, EscalationEvent, build_traceability_manifest
from .subtask_refiner import run_stepwise_subtask_refinement


def _default_hole_llm_client(
    llm_client: LlmClient | None,
    model_config: ModelConfig | None,
) -> tuple[LlmClient, str]:
    cfg = model_config or ModelConfig(
        name="deepseek",
        provider="deepseek",
        model_id="deepseek-chat",
        api_key_env="DEEPSEEK_API_KEY",
        base_url=default_base_url("deepseek"),
    )
    client = llm_client or create_llm_client(cfg)
    return client, cfg.model_id


def _resolve_hole_provider(
    *,
    hole_provider: CandidateProvider | None,
    llm_client: LlmClient | None,
    model_config: ModelConfig | None,
    recorder: LlmTraceRecorder,
) -> CandidateProvider:
    if hole_provider is not None:
        if isinstance(hole_provider, LlmCandidateProvider) and hole_provider.recorder is None:
            hole_provider.recorder = recorder
        return hole_provider
    cfg = model_config or ModelConfig(
        name="deepseek",
        provider="deepseek",
        model_id="deepseek-chat",
        api_key_env="DEEPSEEK_API_KEY",
        base_url=default_base_url("deepseek"),
    )
    client = llm_client or create_llm_client(cfg)
    return LlmCandidateProvider(
        client,
        model=cfg,
        system_prompt=anchor_synthesis_system_prompt(),
        user_prompt_builder=hole_user_prompt_builder,
        recorder=recorder,
        stage="hole_fill",
    )


def _propose_hole_traced(
    provider: CandidateProvider,
    req: CandidateRequest,
    *,
    recorder: LlmTraceRecorder,
    stage: str,
) -> Any:
    if isinstance(provider, LlmCandidateProvider):
        provider.recorder = recorder
        provider.stage = stage
        return provider.propose(req)
    resp = provider.propose(req)
    recorder.record(
        provider=resp.source,
        model_id=resp.source,
        system_prompt="",
        user_prompt=req.requirements,
        response_text=resp.text,
        usage=resp.usage,
        error=resp.error,
        stage=stage,
        attempt=req.attempt,
    )
    return resp


def _run_stage3_4_epoch(
    *,
    epoch: int,
    epoch_dir: Path,
    requirements: str,
    contract: dict[str, Any],
    contract_path: Path,
    verified_cir_path: Path,
    last_verified_text: str,
    client: ConcirClient,
    hole_prov: CandidateProvider,
    verifier: CompositeStaticVerifier,
    codegen_fn: Callable[[Path, Path], dict[str, Any]] | None,
    codegen_mode: str,
    max_hole_rounds: int,
    run_dynamic_conform: bool,
    native_runs: int,
    miri_seeds: int,
    result: E2EResult,
    recorder: LlmTraceRecorder,
    subtasks: list[SubtaskSpec] | None = None,
    taskwise: bool | None = None,
) -> tuple[str, str | None, EscalationEvent | None, dict[str, Any] | None, StaticVerificationReport | None]:
    """Execute Stage 3 (skeleton codegen + hole fill) and Stage 4 (static verify + Loop B)."""
    skeleton_dir = epoch_dir / "skeleton"
    filled_dir = epoch_dir / "filled"
    try:
        if codegen_fn is not None:
            codegen_fn(verified_cir_path, skeleton_dir)
        else:
            default_codegen(verified_cir_path, skeleton_dir, mode=codegen_mode, binary=client.binary)
    except Exception as exc:  # noqa: BLE001
        return "tool_error", f"codegen failed: {exc}", None, None, None

    result.skeleton_dir = str(skeleton_dir)
    result.filled_dir = str(filled_dir)

    holes = holes_of(skeleton_dir)
    fn_holes = fn_holes_of(skeleton_dir)
    type_holes = type_holes_of(skeleton_dir)
    all_hole_entries = list(type_holes) + list(holes) + list(fn_holes)
    current_fills: dict[str, str] = {}
    escalate_now: EscalationEvent | None = None
    last_codegen_filled: dict[str, Any] | None = None

    eff_taskwise = bool(taskwise) if taskwise is not None else isinstance(hole_prov, LlmCandidateProvider)

    if all_hole_entries and eff_taskwise:
        sw_status, sw_err, sw_esc, sw_cg, sw_fills = run_stepwise_subtask_refinement(
            epoch=epoch,
            skeleton_dir=skeleton_dir,
            filled_dir=filled_dir,
            requirements=requirements,
            contract=contract,
            last_verified_text=last_verified_text,
            subtasks=subtasks,
            all_hole_entries=all_hole_entries,
            hole_prov=hole_prov,
            verifier=verifier,
            max_hole_rounds=max_hole_rounds,
            result=result,
            recorder=recorder,
            propose_fn=_propose_hole_traced,
        )
        current_fills = sw_fills
        if sw_cg is not None:
            last_codegen_filled = sw_cg
        if sw_status != "ok":
            result.fills = dict(current_fills)
            return sw_status, sw_err, sw_esc, last_codegen_filled, None
        cmap_path = filled_dir / "codegen_filled.json"
    elif all_hole_entries:
        prompt_text = build_hole_fill_prompt(skeleton_dir, requirements)
        hole_req = CandidateRequest(
            requirements=prompt_text,
            contract=contract,
            feedback=None,
            attempt=1,
            current_program=last_verified_text,
        )
        hole_resp = _propose_hole_traced(
            hole_prov,
            hole_req,
            recorder=recorder,
            stage=f"hole_fill_epoch{epoch}",
        )
        fill_rec: dict[str, Any] = {
            "epoch": epoch,
            "round": 0,
            "kind": "initial_fill",
            "target_holes": [h["id"] for h in all_hole_entries],
            "source": hole_resp.source,
        }
        result.hole_rounds.append(fill_rec)
        if hole_resp.error:
            return "failed", f"hole provider error: {hole_resp.error}", None, None, None

        parsed_fills, esc = parse_hole_reply(hole_resp.text)
        if esc is not None:
            fill_rec["result"] = "escalate"
            fill_rec["escalation"] = esc
            escalate_now = EscalationEvent(
                index=len(result.escalations) + 1,
                source="hole_provider_explicit",
                reason=esc["reason"],
                module=esc.get("module"),
                offending_holes=[h["id"] for h in all_hole_entries],
                req_clauses=sorted({str(r) for h in all_hole_entries for r in (h.get("req") or [])}),
            )
            recorder.attach_last_verifier_outcome(
                status="escalate",
                feedback={"reason": esc["reason"]},
                stage=f"hole_fill_epoch{epoch}",
            )
            return "escalate", None, escalate_now, last_codegen_filled, None

        if parsed_fills is None:
            recorder.attach_last_verifier_outcome(
                status="parse_error",
                feedback="hole provider returned invalid JSON",
                stage=f"hole_fill_epoch{epoch}",
            )
            return "failed", "hole provider returned invalid JSON", None, None, None

        current_fills = parsed_fills
        fill_rec["result"] = "filled"
        fill_rec["applied"] = sorted(current_fills.keys())

        fill_info = fill_holes_marked(skeleton_dir, filled_dir, current_fills)
        cmap_path = Path(fill_info["codegen_filled_path"])
        last_codegen_filled = json.loads(cmap_path.read_text(encoding="utf-8"))
    else:
        if filled_dir.exists():
            shutil.rmtree(filled_dir)
        shutil.copytree(skeleton_dir, filled_dir)
        cmap_path = filled_dir / "codegen_filled.json"
        last_codegen_filled = augment_codegen_map_with_hole_ranges(
            skeleton_dir, filled_dir, {}, out_path=cmap_path
        )

    result.fills = dict(current_fills)

    # ---- Stage 4: Static Verification + Loop B (Hole-Local Repair) ----
    static_report = verifier.verify(
        skeleton_dir=skeleton_dir,
        filled_dir=filled_dir,
        spec_path=verified_cir_path,
        contract_path=contract_path,
        codegen_map_path=cmap_path,
        fills=current_fills,
    )
    last_static_report = static_report
    result.static_report = static_report.as_dict()
    if static_report.metadata.get("codegen_filled_path"):
        cf_path = Path(static_report.metadata["codegen_filled_path"])
        if cf_path.is_file():
            last_codegen_filled = json.loads(cf_path.read_text(encoding="utf-8"))

    if all_hole_entries:
        recorder.attach_last_verifier_outcome(
            status=static_report.status,
            feedback={"offending_holes": static_report.offending_holes},
            stage=f"hole_fill_epoch{epoch}",
        )

    repair_round = 0
    while (
        static_report.status in ("fail_hole", "fail_refinement")
        and static_report.offending_holes
        and repair_round < max_hole_rounds
    ):
        repair_round += 1
        offending = list(static_report.offending_holes)
        repair_prompt = build_hole_repair_prompt(
            skeleton_dir,
            requirements,
            offending,
            current_fills,
            static_report.violations,
        )
        repair_req = CandidateRequest(
            requirements=repair_prompt,
            contract=contract,
            feedback=json.dumps(
                [v.as_dict() for v in static_report.violations],
                ensure_ascii=False,
                indent=2,
            ),
            attempt=repair_round,
            previous_candidate=json.dumps(
                {h: current_fills.get(h, "") for h in offending}, ensure_ascii=False
            ),
            current_program=last_verified_text,
        )
        repair_resp = _propose_hole_traced(
            hole_prov,
            repair_req,
            recorder=recorder,
            stage=f"hole_repair_epoch{epoch}_r{repair_round}",
        )
        rep_rec: dict[str, Any] = {
            "epoch": epoch,
            "round": repair_round,
            "kind": "hole_repair",
            "target_holes": offending,
            "source": repair_resp.source,
        }
        result.hole_rounds.append(rep_rec)
        if repair_resp.error:
            rep_rec["result"] = "provider_error"
            rep_rec["error"] = repair_resp.error
            break

        parsed_patch, esc = parse_hole_reply(repair_resp.text)
        if esc is not None:
            rep_rec["result"] = "escalate"
            rep_rec["escalation"] = esc
            escalate_now = EscalationEvent(
                index=len(result.escalations) + 1,
                source="hole_provider_explicit",
                reason=esc["reason"],
                module=esc.get("module"),
                offending_holes=offending,
                req_clauses=sorted({r for v in static_report.violations for r in v.req_clauses}),
                violations=[v.as_dict() for v in static_report.violations],
            )
            recorder.attach_last_verifier_outcome(
                status="escalate",
                feedback={"reason": esc["reason"]},
                stage=f"hole_repair_epoch{epoch}_r{repair_round}",
            )
            return "escalate", None, escalate_now, last_codegen_filled, last_static_report

        if parsed_patch is None:
            rep_rec["result"] = "parse_error"
            recorder.attach_last_verifier_outcome(
                status="parse_error",
                feedback="hole repair returned invalid JSON",
                stage=f"hole_repair_epoch{epoch}_r{repair_round}",
            )
            continue

        updated: list[str] = []
        for hid in offending:
            if hid in parsed_patch:
                current_fills[hid] = parsed_patch[hid]
                updated.append(hid)
        rep_rec["updated_holes"] = updated
        result.fills = dict(current_fills)

        fill_info = fill_holes_marked(skeleton_dir, filled_dir, current_fills)
        cmap_path = Path(fill_info["codegen_filled_path"])
        last_codegen_filled = json.loads(cmap_path.read_text(encoding="utf-8"))

        static_report = verifier.verify(
            skeleton_dir=skeleton_dir,
            filled_dir=filled_dir,
            spec_path=verified_cir_path,
            contract_path=contract_path,
            codegen_map_path=cmap_path,
            fills=current_fills,
        )
        last_static_report = static_report
        result.static_report = static_report.as_dict()
        rep_rec["verify_status"] = static_report.status
        recorder.attach_last_verifier_outcome(
            status=static_report.status,
            feedback={"repair_round": repair_round, "offending_holes": static_report.offending_holes},
            stage=f"hole_repair_epoch{epoch}_r{repair_round}",
        )
        if static_report.status == "pass":
            rep_rec["result"] = "repaired"
            break
        rep_rec["result"] = static_report.status

    if static_report.status == "pass":
        checks_exec = [
            str(pr["plugin"])
            for pr in (static_report.plugin_reports or [])
            if isinstance(pr, dict) and pr.get("plugin")
        ]
        if run_dynamic_conform:
            effective_mode = (last_codegen_filled or {}).get("mode") or codegen_mode
            if effective_mode == "anchor":
                result.dynamic_report = {
                    "skipped": True,
                    "mode": "anchor",
                    "dynamic_conformance_status": "not_applicable_anchor",
                    "reason": "Anchor Safe Rust emits zero-instrumentation std::sync primitives without cir_trace",
                }
                result.verification_scope = "static_only_dynamic_skipped"
                result.checks_executed = checks_exec
                result.checks_skipped = ["dynamic_conformance"]
                result.dynamic_conformance_status = "not_applicable_anchor"
                return "verified_static_only", None, None, last_codegen_filled, last_static_report
            if int(native_runs) + int(miri_seeds) <= 0:
                result.dynamic_report = {
                    "verdict": "invalid_config",
                    "passed": False,
                    "requested": True,
                    "required": True,
                    "bounded_finite_traces_only": True,
                    "traces_planned": 0,
                    "traces_attempted": 0,
                    "traces_total": 0,
                    "conformant": 0,
                    "violation": 0,
                    "timeout": 0,
                    "hang_suspect": 0,
                    "missing": 0,
                    "parse_or_tool_error": 0,
                    "reason": "run_dynamic_conform=True requires native_runs + miri_seeds >= 1",
                }
                result.verification_scope = "static_and_dynamic"
                result.checks_executed = checks_exec
                result.checks_skipped = ["dynamic_conformance"]
                result.dynamic_conformance_status = "invalid_config"
                return (
                    "failed",
                    "dynamic conformance requested with native_runs + miri_seeds <= 0",
                    None,
                    last_codegen_filled,
                    last_static_report,
                )
            traces = collect_traces(
                filled_dir,
                native_runs=native_runs,
                miri_seeds=miri_seeds,
                run_miri=miri_seeds > 0,
                calls_dir=epoch_dir / "dynamic-traces",
            )
            dyn = conform_all(
                verified_cir_path,
                traces,
                binary=client.binary,
                planned_native_runs=native_runs,
                planned_miri_seeds=miri_seeds,
                requested=True,
                required=True,
            )
            result.dynamic_report = dyn
            result.verification_scope = "static_and_dynamic"
            result.checks_executed = checks_exec + ["dynamic_conformance"]
            result.checks_skipped = []
            dyn_verdict = str(dyn.get("verdict") or ("pass" if dyn.get("passed") else "fail"))
            if not dyn.get("passed"):
                result.dynamic_conformance_status = dyn_verdict
                out_status = "unknown" if dyn_verdict in ("insufficient_evidence", "incomplete") else "failed"
                reason = (
                    f"dynamic conformance reported {dyn.get('violation', 0)} violation(s)"
                    if dyn.get("violation", 0) > 0
                    else (
                        f"dynamic conformance did not pass (verdict={dyn_verdict}, conformant={dyn.get('conformant', 0)}/{dyn.get('traces_total', 0)}, "
                        f"timeout={dyn.get('timeout', 0)}, missing={dyn.get('missing', 0)}, error={dyn.get('parse_or_tool_error', 0)})"
                    )
                )
                return (
                    out_status,
                    reason,
                    None,
                    last_codegen_filled,
                    last_static_report,
                )
            result.dynamic_conformance_status = "pass"
            return "verified", None, None, last_codegen_filled, last_static_report
        result.verification_scope = "static_only"
        result.checks_executed = checks_exec
        result.checks_skipped = ["dynamic_conformance"]
        result.dynamic_conformance_status = "not_requested"
        return "verified", None, None, last_codegen_filled, last_static_report

    if static_report.status == "unknown":
        return (
            "unknown",
            static_report.error or "static verification returned unknown",
            None,
            last_codegen_filled,
            last_static_report,
        )

    if static_report.offending_holes:
        src = "hole_repair_exhausted"
        reason = (
            f"hole-local repair exhausted {max_hole_rounds} round(s) with "
            f"unresolved violations in holes {static_report.offending_holes}"
        )
    elif static_report.status == "fail_skeleton":
        src = "skeleton_fail"
        reason = "skeleton integrity check failed outside holes"
    else:
        src = "refinement_non_hole"
        reason = (
            static_report.error
            or f"static verification failed with status '{static_report.status}'"
        )
    escalate_now = EscalationEvent(
        index=len(result.escalations) + 1,
        source=src,
        reason=reason,
        module=None,
        offending_holes=list(static_report.offending_holes),
        req_clauses=sorted({r for v in static_report.violations for r in v.req_clauses}),
        violations=[v.as_dict() for v in static_report.violations],
    )
    return "escalate", None, escalate_now, last_codegen_filled, last_static_report


def build_approved_plan(
    plan: PlanBundle | Path | str,
    *,
    client: ConcirClient,
    out_dir: Path | str | None = None,
    llm_client: LlmClient | None = None,
    model_config: ModelConfig | None = None,
    hole_provider: CandidateProvider | None = None,
    static_verifier: CompositeStaticVerifier | None = None,
    max_hole_rounds: int = 3,
    max_escalations: int = 1,
    require_approval: bool = True,
    approve: bool = False,
    auto_escalate_replan: bool = False,
    run_dynamic_conform: bool = False,
    native_runs: int = 10,
    miri_seeds: int = 0,
    modular_refinement: bool = False,
    focus_modules: list[str] | None = None,
    codegen_fn: Callable[[Path, Path], dict[str, Any]] | None = None,
    codegen_mode: str = "anchor",
    taskwise: bool | None = None,
    intent_provider: CandidateProvider | None = None,
    scir_provider: CandidateProvider | None = None,
    repair_provider: CandidateProvider | None = None,
    blueprint_provider: CandidateProvider | None = None,
    approval_source: str = "user_explicit",
    approved_by: str = "cli",
) -> E2EResult:
    """Compile and verify Rust skeleton + filled crate from a Verified PlanBundle (Stage 3-4)."""
    loaded_plan = plan if isinstance(plan, PlanBundle) else PlanBundle.load(plan)
    base_out = out_dir or (
        Path(loaded_plan.out_dir) / "build" if loaded_plan.out_dir else Path("out/build")
    )
    run_dir = exclusive_run_dir(base_out, prefix="build")
    recorder = LlmTraceRecorder(run_dir / "llm_trace")
    result = E2EResult(
        status="failed",
        out_dir=str(run_dir),
        plan_dir=loaded_plan.out_dir,
        llm_trace_dir=str(recorder.trace_dir),
    )

    def _write_res() -> None:
        write_json(run_dir / "e2e_result.json", result.as_dict())

    if int(loaded_plan.plan_schema_version) < 2:
        result.error = (
            "Legacy PlanBundle schema v1 cannot be built directly: upgrade with "
            "migrate_legacy_plan_bundle() and re-verify/approve before building."
        )
        _write_res()
        return result

    if loaded_plan.needs_reverification:
        result.error = (
            "Plan requires re-verification (needs_reverification=True): call reverify_plan_bundle() "
            "with a real ConcirClient before approving or building."
        )
        _write_res()
        return result

    if not loaded_plan.plan_hash:
        result.error = "Plan integrity error: missing plan_hash (re-run plan/revise before building)."
        _write_res()
        return result

    expected_hash = loaded_plan.compute_hash()
    if loaded_plan.plan_hash != expected_hash:
        result.error = (
            "Plan integrity hash mismatch: contract, intent, SCIR, lowered CIR, or proof changed "
            "outside Plan Mode; re-run plan/revise before building."
        )
        _write_res()
        return result

    if loaded_plan.effective_cir() is None:
        result.error = "Plan integrity error: missing lowered_cir/repaired_cir; run Plan Mode verification before building."
        _write_res()
        return result

    if str(loaded_plan.proof_summary.status).upper() != "PASS" or not loaded_plan.proof_summary.complete:
        result.error = (
            f"Plan proof summary is not complete PASS (status={loaded_plan.proof_summary.status}, "
            f"complete={loaded_plan.proof_summary.complete}); cannot build."
        )
        _write_res()
        return result

    if loaded_plan.needs_plan_reapproval:
        result.status = "needs_plan_reapproval"
        result.error = (
            "Plan has unacknowledged requirement changes (needs_plan_reapproval=True); "
            "review requirement_diff and approve explicitly before building."
        )
        _write_res()
        return result

    if approve and not loaded_plan.approved:
        try:
            loaded_plan = approve_plan(
                loaded_plan,
                approval_source=approval_source,
                approved_by=approved_by,
            )
        except ValueError as exc:
            result.error = str(exc)
            _write_res()
            return result
        if loaded_plan.out_dir and Path(loaded_plan.out_dir).is_dir():
            loaded_plan.save(loaded_plan.out_dir)

    if require_approval and not loaded_plan.approved:
        result.error = (
            "Plan is not yet approved. Inspect plan.md and re-run with --approve / approve=True."
        )
        _write_res()
        return result

    active_plan = loaded_plan
    verifier = static_verifier or CompositeStaticVerifier([
        AstHolePurityPlugin(),
        O3DataGuardPlugin(),
        SpnMirRefinementPlugin(
            client=client,
            modular=modular_refinement,
            focus_modules=focus_modules,
        ),
    ])
    hole_prov = _resolve_hole_provider(
        hole_provider=hole_provider,
        llm_client=llm_client,
        model_config=model_config,
        recorder=recorder,
    )

    last_verified_program_dict: dict[str, Any] | None = None
    last_trace_map: dict[str, Any] | None = None
    last_codegen_filled: dict[str, Any] | None = None
    last_static_report: StaticVerificationReport | None = None

    def _finalize(status: str, error: str | None = None) -> E2EResult:
        result.status = status
        result.error = error
        requirements_text = (
            active_plan.intent.render_context_markdown() + "\n\n" + active_plan.plan_md
        )
        manifest = build_traceability_manifest(
            status=status,
            requirements=requirements_text,
            contract=active_plan.contract,
            program_dict=last_verified_program_dict,
            trace_map=last_trace_map,
            codegen_filled=last_codegen_filled,
            model_report=result.model_report,
            static_report=last_static_report,
            dynamic_report=result.dynamic_report,
            escalations=result.escalations,
            hole_rounds=result.hole_rounds,
            requirements_clauses=active_plan.intent.goal_map(),
            formalization={
                "intent_contract": active_plan.intent.as_dict(),
                "plan_hash": active_plan.plan_hash,
                "previous_plan_hash": active_plan.previous_plan_hash,
                "approved": active_plan.approved,
                "approval_source": active_plan.approval_source,
                "approved_by": active_plan.approved_by,
                "task_identity_id": active_plan.task_identity_id,
                "verification_config": active_plan.verification_config,
                "proof_summary": active_plan.proof_summary.as_dict(),
            },
            nl_explanations=active_plan.contract_explanation,
            subtask_reports=result.subtask_reports,
            epoch_records=result.epoch_records,
            client=client,
        )
        manifest_path = write_json(run_dir / "traceability_manifest.json", manifest)
        result.manifest = manifest
        result.manifest_path = str(manifest_path)
        result.vacuity_status = manifest.get("vacuity_status")
        result.modular_reports = manifest.get("modular_reports")
        _write_res()
        return result

    total_epochs = (max_escalations + 1) if auto_escalate_replan else 1
    for epoch in range(total_epochs):
        epoch_dir = run_dir / f"epoch-{epoch}"
        epoch_dir.mkdir(parents=True, exist_ok=True)

        # Isolate per-epoch verification evidence so failed later epochs cannot leak prior PASS artifacts.
        result.static_report = None
        result.dynamic_report = None
        result.subtask_reports = []
        last_codegen_filled = None
        last_static_report = None

        active_cir = active_plan.effective_cir()
        if active_cir is None:
            return _finalize("failed", f"PlanBundle epoch {epoch} has no lowered_cir/repaired_cir")
        last_verified_program_dict = active_cir
        last_trace_map = active_plan.trace_map
        verified_cir_path = write_json(epoch_dir / "verified.cir.json", active_cir)
        contract_path = write_json(epoch_dir / "contract.json", active_plan.contract)
        result.verified_cir_path = str(verified_cir_path)
        result.model_report = active_plan.proof_summary.as_dict()
        if active_plan.trace_map is not None:
            tm_path = write_json(epoch_dir / "trace_map.json", active_plan.trace_map)
            result.trace_map_path = str(tm_path)

        requirements_text = (
            active_plan.intent.render_context_markdown()
            + "\n\n## Approved Plan\n"
            + active_plan.plan_md
        )
        status, err, esc, cg_filled, st_report = _run_stage3_4_epoch(
            epoch=epoch,
            epoch_dir=epoch_dir,
            requirements=requirements_text,
            contract=active_plan.contract,
            contract_path=contract_path,
            verified_cir_path=verified_cir_path,
            last_verified_text=json.dumps(active_cir, ensure_ascii=False, indent=2),
            client=client,
            hole_prov=hole_prov,
            verifier=verifier,
            codegen_fn=codegen_fn,
            codegen_mode=codegen_mode,
            max_hole_rounds=max_hole_rounds,
            run_dynamic_conform=run_dynamic_conform,
            native_runs=native_runs,
            miri_seeds=miri_seeds,
            result=result,
            recorder=recorder,
            subtasks=active_plan.intent.subtasks,
            taskwise=taskwise,
        )
        last_codegen_filled = cg_filled
        last_static_report = st_report
        result.epoch_records.append(
            {
                "epoch": epoch,
                "status": status,
                "error": err,
                "plan_hash": active_plan.plan_hash,
                "static_report": copy.deepcopy(result.static_report),
                "dynamic_report": copy.deepcopy(result.dynamic_report),
                "subtask_reports": copy.deepcopy(result.subtask_reports),
            }
        )

        if status != "escalate":
            return _finalize(status, err)

        assert esc is not None
        result.escalations.append(esc.as_dict())
        if not auto_escalate_replan or epoch >= max_escalations:
            return _finalize(
                "needs_plan_reapproval",
                f"Post-codegen escalation requires Plan revision & re-approval: {esc.reason}",
            )

        feedback_msg = (
            "Post-codegen static verification could not resolve violations within SeqHole/TypeHole "
            f"boundaries ({esc.source}): {esc.reason}. Revise the SCIR design/subtasks without weakening mandatory goals or strengthening environment assumptions."
        )
        revised = revise_plan(
            active_plan,
            feedback_msg,
            client=client,
            out_dir=run_dir / f"replan-epoch-{epoch + 1}",
            llm_client=llm_client,
            model_config=model_config,
            intent_provider=intent_provider,
            scir_provider=scir_provider,
            repair_provider=repair_provider,
            blueprint_provider=blueprint_provider,
            approve=False,
            allow_requirement_change=False,
        )
        req_diff = revised.requirement_diff or {}
        if revised.needs_plan_reapproval or not bool(req_diff.get("preserves_requirements", True)):
            active_plan = revised
            return _finalize(
                "needs_plan_reapproval",
                "Auto-replan proposed requirement/assumption changes; halted for explicit user re-approval.",
            )
        try:
            active_plan = approve_plan(
                revised,
                approval_source="automated_replan_preserving",
                approved_by="pipeline",
            )
        except ValueError as exc:
            active_plan = revised
            return _finalize(
                "needs_plan_reapproval",
                f"Auto-replan did not achieve approvable PASS state: {exc}",
            )

    return _finalize("failed", "build terminated without verification")


def run_e2e_pipeline(
    *,
    requirements: str | None = None,
    contract: dict[str, Any] | None = None,
    client: ConcirClient,
    cir_provider: CandidateProvider | None = None,
    hole_provider: CandidateProvider | None = None,
    out_dir: Path | str,
    static_verifier: CompositeStaticVerifier | None = None,
    max_cir_rounds: int = 4,
    max_hole_rounds: int = 3,
    max_escalations: int = 2,
    engine: str = "petri",
    initial_program: Path | str | None = None,
    run_summarize: bool = False,
    run_dynamic_conform: bool = False,
    native_runs: int = 10,
    miri_seeds: int = 0,
    requirements_clauses: dict[str, str] | None = None,
    codegen_fn: Callable[[Path, Path], dict[str, Any]] | None = None,
    nl_spec: str | None = None,
    llm_client: LlmClient | None = None,
    model_config: ModelConfig | None = None,
    intent_provider: CandidateProvider | None = None,
    scir_provider: CandidateProvider | None = None,
    repair_provider: CandidateProvider | None = None,
    blueprint_provider: CandidateProvider | None = None,
    modular_refinement: bool = False,
    focus_modules: list[str] | None = None,
    req_ir: dict[str, Any] | Path | str | None = None,
    enable_deterministic_repair: bool = True,
    codegen_mode: str = "anchor",
    no_por: bool = False,
    taskwise: bool | None = None,
) -> E2EResult:
    """Run one-shot E2E verification.

    - **NL-first path** (``nl_spec`` provided and ``contract is None``): runs
      ``create_plan(..., approve=True)`` followed by ``build_approved_plan(..., auto_escalate_replan=True)``.
    - **Direct contract+CIR path** (``contract`` provided): preserves direct Loop A -> Stage 3-4
      verification for fixture-based tests and low-level callers.
    """
    if nl_spec is not None and contract is None:
        run_dir = exclusive_run_dir(out_dir, prefix="e2e")
        try:
            plan = create_plan(
                nl_spec,
                client=client,
                out_dir=run_dir / "plan",
                llm_client=llm_client,
                model_config=model_config,
                intent_provider=intent_provider,
                scir_provider=scir_provider or cir_provider,
                repair_provider=repair_provider,
                blueprint_provider=blueprint_provider,
                max_scir_rounds=max_cir_rounds,
                no_por=no_por,
                enable_deterministic_repair=enable_deterministic_repair,
                approve=True,
                unattended=True,
            )
        except Exception as exc:  # noqa: BLE001
            fail_res = E2EResult(
                status="failed",
                out_dir=str(run_dir),
                plan_dir=str(run_dir / "plan"),
                llm_trace_dir=str(run_dir / "plan" / "llm_trace"),
                error=f"Plan Mode failed: {exc}",
            )
            write_json(run_dir / "e2e_result.json", fail_res.as_dict())
            return fail_res
        return build_approved_plan(
            plan,
            client=client,
            out_dir=run_dir / "build",
            llm_client=llm_client,
            model_config=model_config,
            hole_provider=hole_provider,
            static_verifier=static_verifier,
            max_hole_rounds=max_hole_rounds,
            max_escalations=max_escalations,
            require_approval=True,
            approve=True,
            approval_source="automated_e2e",
            approved_by="pipeline",
            auto_escalate_replan=True,
            run_dynamic_conform=run_dynamic_conform,
            native_runs=native_runs,
            miri_seeds=miri_seeds,
            modular_refinement=modular_refinement,
            focus_modules=focus_modules,
            codegen_fn=codegen_fn,
            codegen_mode=codegen_mode,
            taskwise=taskwise,
            intent_provider=intent_provider,
            scir_provider=scir_provider or cir_provider,
            repair_provider=repair_provider,
            blueprint_provider=blueprint_provider,
        )

    if contract is None:
        raise ValueError("run_e2e_pipeline requires nl_spec (NL-only path) or explicit contract")

    run_dir = exclusive_run_dir(out_dir, prefix="e2e")
    recorder = LlmTraceRecorder(run_dir / "llm_trace")
    result = E2EResult(status="failed", out_dir=str(run_dir), llm_trace_dir=str(recorder.trace_dir))
    active_requirements = requirements or nl_spec or ""
    active_clauses = dict(requirements_clauses) if requirements_clauses else None
    nl_explanations_dict = explain_contract_data(contract, client=client).as_dict()
    result.nl_explanations = nl_explanations_dict

    def _write_e2e_result() -> None:
        write_json(run_dir / "e2e_result.json", result.as_dict())

    contract_path = write_json(run_dir / "contract.json", contract)
    req_ir_path: Path | None = None
    if req_ir is not None:
        req_ir_dict = (
            dict(req_ir)
            if isinstance(req_ir, dict)
            else json.loads(Path(req_ir).expanduser().resolve().read_text(encoding="utf-8"))
        )
        req_ir_path = write_json(run_dir / "req_ir.json", req_ir_dict)
        chk_res = client.check_req(
            req_ir_path, contract=contract_path, out_path=run_dir / "req_check.json"
        )
        result.req_net_check = chk_res.payload or {"status": chk_res.status, "error": chk_res.error}
        if not chk_res.is_semantic:
            result.error = chk_res.error or f"req_ir check-req failed: {chk_res.status}"
            _write_e2e_result()
            return result
        if chk_res.status in ("fail", "invalid", "unsupported"):
            result.error = f"Requirement Net N_req check-req returned {chk_res.status}"
            _write_e2e_result()
            return result
        if chk_res.status == "unknown":
            result.status = "unknown"
            result.error = "Requirement Net N_req check-req returned unknown (truncated)"
            _write_e2e_result()
            return result
    hole_prov = _resolve_hole_provider(
        hole_provider=hole_provider or cir_provider,
        llm_client=llm_client,
        model_config=model_config,
        recorder=recorder,
    )
    verifier = static_verifier or CompositeStaticVerifier([
        AstHolePurityPlugin(),
        O3DataGuardPlugin(),
        SpnMirRefinementPlugin(
            client=client,
            modular=modular_refinement,
            focus_modules=focus_modules,
        ),
    ])

    escalation_feedback: dict[str, Any] | None = None
    last_verified_program_dict: dict[str, Any] | None = None
    last_verified_text: str | None = None
    last_trace_map: dict[str, Any] | None = None
    last_codegen_filled: dict[str, Any] | None = None
    last_static_report: StaticVerificationReport | None = None
    use_initial = initial_program

    def _finalize(status: str, error: str | None = None) -> E2EResult:
        result.status = status
        result.error = error
        manifest = build_traceability_manifest(
            status=status,
            requirements=active_requirements,
            contract=contract,
            program_dict=last_verified_program_dict,
            trace_map=last_trace_map,
            codegen_filled=last_codegen_filled,
            model_report=result.model_report,
            static_report=last_static_report,
            dynamic_report=result.dynamic_report,
            escalations=result.escalations,
            hole_rounds=result.hole_rounds,
            requirements_clauses=active_clauses,
            nl_explanations=nl_explanations_dict,
            req_net_check=result.req_net_check,
            design_refinement=result.design_refinement,
            subtask_reports=result.subtask_reports,
            epoch_records=result.epoch_records,
            client=client,
        )
        manifest_path = write_json(run_dir / "traceability_manifest.json", manifest)
        result.manifest = manifest
        result.manifest_path = str(manifest_path)
        result.vacuity_status = manifest.get("vacuity_status")
        result.modular_reports = manifest.get("modular_reports")
        _write_e2e_result()
        return result

    for epoch in range(max_escalations + 1):
        epoch_dir = run_dir / f"epoch-{epoch}"
        epoch_dir.mkdir(parents=True, exist_ok=True)

        # Isolate per-epoch verification evidence so prior epoch outputs never carry over on failure.
        result.static_report = None
        result.dynamic_report = None
        result.subtask_reports = []
        result.model_report = None
        result.design_refinement = None
        result.verified_cir_path = None
        result.trace_map_path = None
        last_verified_program_dict = None
        last_verified_text = None
        last_trace_map = None
        last_codegen_filled = None
        last_static_report = None

        verified_cir_path: Path | None = None
        verified_program_dict: dict[str, Any] | None = None
        epoch_trace_map: dict[str, Any] | None = None
        epoch_trace_map_path: Path | None = None
        cir_feedback: dict[str, Any] | None = escalation_feedback
        previous_cir_text: str | None = last_verified_text

        for cir_attempt in range(1, max(1, max_cir_rounds) + 1):
            attempt_dir = epoch_dir / f"cir-{cir_attempt}"
            attempt_dir.mkdir(parents=True, exist_ok=True)
            round_rec: dict[str, Any] = {
                "epoch": epoch,
                "attempt": cir_attempt,
                "escalated": escalation_feedback is not None and cir_attempt == 1,
            }
            result.cir_rounds.append(round_rec)

            if use_initial is not None:
                raw_text = Path(use_initial).expanduser().resolve().read_text(encoding="utf-8")
                round_rec["source"] = "initial"
                use_initial = None
            else:
                if cir_provider is None:
                    return _finalize("failed", "cir_provider is required when initial_program is not set")
                req = CandidateRequest(
                    requirements=active_requirements,
                    contract=contract,
                    feedback=render_feedback(cir_feedback) if cir_feedback else None,
                    attempt=cir_attempt,
                    previous_candidate=previous_cir_text,
                    current_program=(
                        json.dumps(last_verified_program_dict, ensure_ascii=False)
                        if last_verified_program_dict is not None
                        else None
                    ),
                )
                resp = cir_provider.propose(req)
                round_rec["source"] = resp.source
                if resp.error:
                    round_rec["result"] = "provider_error"
                    round_rec["error"] = resp.error
                    cir_feedback = {"stage": "cir_provider", "error": resp.error}
                    continue
                raw_text = resp.text

            (attempt_dir / "raw.txt").write_text(raw_text, encoding="utf-8")
            previous_cir_text = raw_text

            try:
                parsed = json.loads(extract_json(raw_text))
            except json.JSONDecodeError as exc:
                round_rec["result"] = "parse_error"
                cir_feedback = {"stage": "parse", "error": f"invalid JSON: {exc}"}
                continue
            if not isinstance(parsed, dict):
                round_rec["result"] = "parse_error"
                cir_feedback = {"stage": "parse", "error": "candidate must be a JSON object"}
                continue

            raw_cir_path = attempt_dir / "candidate.cir.json"
            raw_cir_path.write_text(
                json.dumps(parsed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )

            ver = verify_model_candidate(
                client=client,
                program_dict=parsed,
                program_path=raw_cir_path,
                contract_path=contract_path,
                attempt_dir=attempt_dir,
                engine=engine,
                run_summarize=run_summarize,
                req_ir_path=req_ir_path,
                no_por=no_por,
            )
            if ver.lower_res is not None:
                round_rec["lower_status"] = ver.lower_res.status
            if ver.trace_map is not None:
                epoch_trace_map = ver.trace_map
                epoch_trace_map_path = ver.trace_map_path
            if ver.check_res is not None:
                round_rec["check_status"] = ver.check_res.status
            if ver.support_res is not None:
                round_rec["support_status"] = ver.support_res.status
            if ver.summarize_res is not None:
                round_rec["summarize_status"] = ver.summarize_res.status
            if ver.explore_res is not None:
                round_rec["explore_outcome"] = ver.explore_res.outcome
                round_rec["explore_complete"] = ver.explore_res.complete
                result.model_report = ver.explore_res.payload
            if ver.design_res is not None:
                round_rec["design_refinement_status"] = ver.design_res.status
                result.design_refinement = ver.design_res.payload

            if ver.decision == "tool_error":
                return _finalize("tool_error", ver.error or "backend failed")
            if ver.decision == "design_refinement_unknown":
                return _finalize("unknown", ver.error)
            if ver.decision == "check_schema_error":
                round_rec["result"] = "check_schema_error"
                cir_feedback = ver.feedback
                continue
            if ver.decision == "check_invalid" and ver.check_res is not None:
                round_rec["result"] = "check_invalid"
                cir_feedback = build_check_feedback(ver.check_res)
                continue
            if ver.accepted:
                round_rec["result"] = "accepted"
                verified_cir_path = ver.active_cir_path
                verified_program_dict = ver.active_program
                break

            triage = triage_verification_failure(ver)
            round_rec["triage_category"] = triage.triage_category
            if (
                enable_deterministic_repair
                and triage.can_deterministic_repair
                and ver.decision == "explore_fail"
            ):
                _det_res, det_ver = try_deterministic_lock_repair(
                    client,
                    ver.active_cir_path,
                    contract_path,
                    attempt_dir,
                    engine=engine,
                    run_summarize=run_summarize,
                    req_ir_path=req_ir_path,
                )
                if det_ver is not None and det_ver.accepted:
                    round_rec["result"] = "accepted_deterministic_repair"
                    if det_ver.explore_res is not None:
                        result.model_report = det_ver.explore_res.payload
                    if det_ver.design_res is not None:
                        result.design_refinement = det_ver.design_res.payload
                    verified_cir_path = det_ver.active_cir_path
                    verified_program_dict = det_ver.active_program
                    break

            if ver.decision in (
                "lower_schema_error",
                "lower_invalid",
                "lower_fail",
                "lower_unsupported",
                "lower_unknown",
                "unsupported",
                "cross_module_lock_cycle",
            ) or ver.decision.startswith("design_refinement_"):
                round_rec["result"] = ver.decision
                cir_feedback = dict(ver.feedback)
                cir_feedback["triage"] = triage.as_dict()
                continue

            if ver.explore_res is not None:
                round_rec["result"] = f"explore_{ver.explore_res.status}"
                cir_feedback = build_explore_feedback(ver.explore_res)
                cir_feedback["triage"] = triage.as_dict()
            else:
                round_rec["result"] = ver.decision
                cir_feedback = dict(ver.feedback)
                cir_feedback["triage"] = triage.as_dict()

        if verified_cir_path is None or verified_program_dict is None:
            result.epoch_records.append(
                {
                    "epoch": epoch,
                    "status": "failed",
                    "error": f"Stage 2 CIR verification did not reach complete PASS within {max_cir_rounds} rounds (epoch {epoch})",
                    "model_report": copy.deepcopy(result.model_report),
                    "static_report": None,
                    "dynamic_report": None,
                    "subtask_reports": [],
                }
            )
            return _finalize(
                "failed",
                f"Stage 2 CIR verification did not reach complete PASS within {max_cir_rounds} rounds (epoch {epoch})",
            )

        last_verified_program_dict = verified_program_dict
        last_verified_text = json.dumps(verified_program_dict, ensure_ascii=False, indent=2)
        last_trace_map = epoch_trace_map
        result.verified_cir_path = str(verified_cir_path)
        result.trace_map_path = str(epoch_trace_map_path) if epoch_trace_map_path else None

        status, err, esc, cg_filled, st_report = _run_stage3_4_epoch(
            epoch=epoch,
            epoch_dir=epoch_dir,
            requirements=active_requirements,
            contract=contract,
            contract_path=contract_path,
            verified_cir_path=verified_cir_path,
            last_verified_text=last_verified_text,
            client=client,
            hole_prov=hole_prov,
            verifier=verifier,
            codegen_fn=codegen_fn,
            codegen_mode=codegen_mode,
            max_hole_rounds=max_hole_rounds,
            run_dynamic_conform=run_dynamic_conform,
            native_runs=native_runs,
            miri_seeds=miri_seeds,
            result=result,
            recorder=recorder,
            subtasks=None,
            taskwise=taskwise,
        )
        last_codegen_filled = cg_filled
        last_static_report = st_report
        result.epoch_records.append(
            {
                "epoch": epoch,
                "status": status,
                "error": err,
                "model_report": copy.deepcopy(result.model_report),
                "static_report": copy.deepcopy(result.static_report),
                "dynamic_report": copy.deepcopy(result.dynamic_report),
                "subtask_reports": copy.deepcopy(result.subtask_reports),
            }
        )

        if status != "escalate":
            return _finalize(status, err)

        assert esc is not None
        result.escalations.append(esc.as_dict())
        if epoch < max_escalations:
            escalation_feedback = {
                "stage": "cross_layer_escalation",
                "escalation": esc.as_dict(),
                "instruction": (
                    "Post-codegen static verification could not be resolved by hole-local repair. "
                    "Revise the CIR/SCIR architecture to address the violations/escalation."
                ),
            }
            continue

        return _finalize(
            "failed",
            f"pipeline failed after {max_escalations} escalation(s): {esc.reason}",
        )

    return _finalize("failed", "pipeline terminated without verification")
