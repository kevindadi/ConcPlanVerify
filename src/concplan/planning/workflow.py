"""Compressed Stage 0-2 Verified Plan Mode workflow (`NL -> IntentContract -> SCIR -> plan.md`)."""

from __future__ import annotations

import copy
import json
import re
import time
from pathlib import Path
from typing import Any

from ..core.concir_client import ConcirClient
from ..core.json_utils import extract_json
from ..core.llm import LlmClient, create_llm_client, default_base_url
from ..core.llm_trace import LlmTraceRecorder
from ..core.models import ModelConfig
from ..core.prompts import (
    build_check_feedback,
    build_explore_feedback,
    plan_blueprint_md_system_prompt,
    plan_intent_contract_system_prompt,
    plan_scir_repair_system_prompt,
    render_feedback,
    scir_generation_system_prompt,
)
from ..core.providers import CandidateProvider, CandidateRequest, CandidateResponse, LlmCandidateProvider
from ..formalize.backend_contract import (
    ensure_implication_non_vacuous,
    explain_contract_data,
    validate_contract_sanity,
)
from ..model_verify.normalize import normalize as normalize_program
from ..model_verify.runner import verify_model_candidate
from ..model_verify.triage import triage_verification_failure, try_deterministic_lock_repair
from .diff import RequirementDiff, diff_intent_contracts
from .models import (
    IntentContract,
    PlanBundle,
    ProofSummary,
    _canonical_json_hash,
    compute_bundle_hash,
    compute_plan_hash,
)
from .validator import render_fallback_plan_markdown, validate_plan_markdown


def _strip_markdown_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return cleaned


def _default_deepseek_model() -> ModelConfig:
    return ModelConfig(
        name="deepseek",
        provider="deepseek",
        model_id="deepseek-chat",
        api_key_env="DEEPSEEK_API_KEY",
        base_url=default_base_url("deepseek"),
    )


def _propose_traced(
    provider: CandidateProvider,
    request: CandidateRequest,
    *,
    recorder: LlmTraceRecorder,
    stage: str,
    system_prompt: str,
) -> CandidateResponse:
    if isinstance(provider, LlmCandidateProvider):
        prev_rec = provider.recorder
        prev_stage = provider.stage
        provider.recorder = recorder
        provider.stage = stage
        try:
            return provider.propose(request)
        finally:
            provider.recorder = prev_rec
            provider.stage = prev_stage

    t0 = time.monotonic()
    resp = provider.propose(request)
    wall_ms = int((time.monotonic() - t0) * 1000)
    recorder.record(
        provider=getattr(provider, "name", "provider"),
        model_id=resp.model_id or getattr(provider, "name", "scripted"),
        system_prompt=system_prompt,
        user_prompt=request.requirements,
        response_text=resp.text,
        usage=resp.usage,
        error=resp.error,
        stage=stage,
        attempt=request.attempt,
        wall_ms=resp.wall_ms or wall_ms,
    )
    return resp


def _build_intent_user_prompt(
    nl_spec: str,
    *,
    feedback: str | None = None,
    previous_intent: IntentContract | None = None,
    user_revision: str | None = None,
) -> str:
    parts = [
        "Synthesize the Intent, Explicit Assumptions (`A1..Ak`), Scope Boundaries, Entities (`main`), and Grounded Contract (`G1..Gn`) JSON from the specification below.",
        "",
        "<user_request>",
        nl_spec.strip(),
        "</user_request>",
    ]
    if previous_intent is not None:
        parts += [
            "",
            "<previous_intent_contract>",
            json.dumps(previous_intent.as_dict(), ensure_ascii=False, indent=2),
            "</previous_intent_contract>",
        ]
    if user_revision:
        parts += [
            "",
            "<user_revision_feedback>",
            user_revision.strip(),
            "</user_revision_feedback>",
        ]
    if feedback:
        parts += ["", "<contract_validation_feedback>", feedback, "</contract_validation_feedback>"]
    parts += ["", "Output ONLY ONE valid JSON object."]
    return "\n".join(parts)


def _build_scir_user_prompt(
    nl_spec: str,
    intent: IntentContract,
    *,
    previous_scir: dict[str, Any] | None = None,
    user_revision: str | None = None,
    feedback: dict[str, Any] | None = None,
) -> str:
    parts = [
        "<user_request>",
        nl_spec.strip(),
        "</user_request>",
        "",
        "<intent_and_assumptions>",
        intent.render_context_markdown().strip(),
        "</intent_and_assumptions>",
        "",
        "<frozen_contract>",
        json.dumps(intent.contract, ensure_ascii=False, indent=2),
        "</frozen_contract>",
    ]
    if previous_scir is not None:
        parts += [
            "",
            "<current_scir>",
            json.dumps(previous_scir, ensure_ascii=False, indent=2),
            "</current_scir>",
        ]
    if user_revision:
        parts += [
            "",
            "<user_revision_feedback>",
            user_revision.strip(),
            "</user_revision_feedback>",
        ]
    if feedback is not None:
        parts += [
            "",
            "<verification_feedback>",
            render_feedback(feedback),
            "</verification_feedback>",
        ]
    parts += ["", "Output ONLY ONE complete valid SCIR JSON object."]
    return "\n".join(parts)


def _build_blueprint_user_prompt(
    *,
    nl_spec: str,
    intent: IntentContract,
    scir: dict[str, Any],
    proof: ProofSummary,
    contract_explanation: dict[str, Any] | None,
    revision_history: list[str],
    out_dir: str,
    feedback: str | None = None,
) -> str:
    parts = [
        f"Target plan output directory: `{out_dir}`",
        "",
        "<user_request>",
        nl_spec.strip(),
        "</user_request>",
    ]
    if revision_history:
        parts += [
            "",
            "<revision_history>",
            json.dumps(revision_history, ensure_ascii=False, indent=2),
            "</revision_history>",
        ]
    parts += [
        "",
        "<intent_and_assumptions>",
        json.dumps(intent.as_dict(), ensure_ascii=False, indent=2),
        "</intent_and_assumptions>",
        "",
        "<contract_explanation>",
        json.dumps(contract_explanation or {}, ensure_ascii=False, indent=2),
        "</contract_explanation>",
        "",
        "<verified_scir>",
        json.dumps(scir, ensure_ascii=False, indent=2),
        "</verified_scir>",
        "",
        "<verification_proof_summary>",
        json.dumps(proof.as_dict(), ensure_ascii=False, indent=2),
        "</verification_proof_summary>",
    ]
    if feedback:
        parts += ["", "<markdown_validation_feedback>", feedback, "</markdown_validation_feedback>"]
    parts += ["", "Output ONLY the raw Markdown text for plan.md (no wrapping code fence around the document)."]
    return "\n".join(parts)


def _make_provider(
    *,
    override: CandidateProvider | None,
    llm_client: LlmClient,
    model_config: ModelConfig,
    system_prompt: str,
    stage: str,
    recorder: LlmTraceRecorder,
) -> CandidateProvider:
    if override is not None:
        return override
    return LlmCandidateProvider(
        llm_client,
        model_config,
        system_prompt=system_prompt,
        user_prompt_builder=lambda r: r.requirements,
        recorder=recorder,
        stage=stage,
    )


def _default_title(nl_spec: str) -> str:
    words = re.findall(r"[A-Za-z0-9]+", nl_spec.lower())[:4]
    return "_".join(words) if words else "concplan_design"


def create_plan(
    nl_spec: str,
    *,
    client: ConcirClient,
    out_dir: Path | str,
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
    max_replan_rounds: int | None = None,
    approve: bool = False,
    allow_requirement_change: bool = False,
    unattended: bool = False,
    strip_localization_feedback: bool = False,
    skip_explore: bool = False,
    _retry_req_diff_round0: bool = False,
    _previous_intent: IntentContract | None = None,
    _previous_scir: dict[str, Any] | None = None,
    _authorized_intent: IntentContract | None = None,
    _task_identity_id: str | None = None,
    _previous_plan_hash: str | None = None,
    _approval_source: str | None = None,
    _approved_by: str | None = None,
    _user_revision: str | None = None,
    _revision_history: list[str] | None = None,
) -> PlanBundle:
    """Run Stage 0-2 Verified Plan Mode (`NL -> IntentContract -> verified SCIR -> plan.md`)."""
    if unattended and allow_requirement_change:
        raise ValueError(
            "Conflicting configuration: unattended=True cannot be combined with allow_requirement_change=True"
        )
    if unattended and _approval_source == "user_explicit":
        raise ValueError("Conflicting configuration: unattended=True cannot record approval_source='user_explicit'")
    if skip_explore and approve:
        raise ValueError("Conflicting configuration: skip_explore=True cannot produce approved plans (approve=True)")
    root = Path(out_dir).expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    trace_dir = root / "llm_trace"
    recorder = LlmTraceRecorder(trace_dir)

    cfg = model_config or _default_deepseek_model()
    raw_llm = llm_client
    if raw_llm is None and not all(
        p is not None for p in (intent_provider, scir_provider, blueprint_provider)
    ):
        raw_llm = create_llm_client(cfg)

    intent_sys = plan_intent_contract_system_prompt()
    scir_sys = scir_generation_system_prompt()
    repair_sys = plan_scir_repair_system_prompt()
    blueprint_sys = plan_blueprint_md_system_prompt()

    p_intent = (
        intent_provider
        if intent_provider is not None
        else _make_provider(
            override=None,
            llm_client=raw_llm,  # type: ignore[arg-type]
            model_config=cfg,
            system_prompt=intent_sys,
            stage="plan_intent_contract",
            recorder=recorder,
        )
    )
    p_scir = (
        scir_provider
        if scir_provider is not None
        else _make_provider(
            override=None,
            llm_client=raw_llm,  # type: ignore[arg-type]
            model_config=cfg,
            system_prompt=scir_sys,
            stage="plan_scir_design",
            recorder=recorder,
        )
    )
    p_repair = (
        repair_provider
        if repair_provider is not None
        else (
            scir_provider
            if (scir_provider is not None and raw_llm is None)
            else _make_provider(
                override=None,
                llm_client=raw_llm,  # type: ignore[arg-type]
                model_config=cfg,
                system_prompt=repair_sys,
                stage="plan_scir_repair",
                recorder=recorder,
            )
        )
    )
    p_blueprint = (
        blueprint_provider
        if blueprint_provider is not None
        else _make_provider(
            override=None,
            llm_client=raw_llm,  # type: ignore[arg-type]
            model_config=cfg,
            system_prompt=blueprint_sys,
            stage="plan_blueprint_md",
            recorder=recorder,
        )
    )

    # ---- Step 1 & Step 2 with Contract Backtracking ----
    eff_replan = (
        max(0, int(max_replan_rounds))
        if max_replan_rounds is not None
        else (0 if intent_provider is not None and not isinstance(intent_provider, LlmCandidateProvider) else 1)
    )
    fallback_title = _default_title(nl_spec)
    scir_dir = root / "scir_attempts"
    scir_dir.mkdir(parents=True, exist_ok=True)
    contract_path = root / "contract.json"

    intent: IntentContract | None = None
    explanation: dict[str, Any] = {}
    verified_scir: dict[str, Any] | None = None
    verified_cir: dict[str, Any] | None = None
    repaired_cir: dict[str, Any] | None = None
    verified_tm: dict[str, Any] | None = None
    verified_ver: Any = None
    repair_mode = "clean"
    rounds_used = 0

    baseline_intent: IntentContract | None = _authorized_intent or _previous_intent
    requirement_diff_result: RequirementDiff | None = None
    needs_reapproval = False
    prev_intent_for_step1 = _previous_intent
    prev_scir_for_step2 = _previous_scir
    intent_fb: str | None = None
    ver_config = {
        "no_por": bool(no_por),
        "enable_deterministic_repair": bool(enable_deterministic_repair),
        "allow_requirement_change": bool(allow_requirement_change),
        "skip_explore": bool(skip_explore),
    }

    for replan_idx in range(eff_replan + 1):
        # ---- Step 1: Intent + Explicit Assumptions + Subtasks + Grounded Contract ----
        intent = None
        explanation = {}
        last_intent_err = "intent_contract synthesis failed"

        for attempt in range(1, max(1, max_intent_rounds) + 1):
            prompt = _build_intent_user_prompt(
                nl_spec,
                feedback=intent_fb,
                previous_intent=prev_intent_for_step1,
                user_revision=_user_revision,
            )
            req = CandidateRequest(
                requirements=prompt,
                contract={},
                feedback=intent_fb,
                attempt=attempt,
            )
            resp = _propose_traced(
                p_intent,
                req,
                recorder=recorder,
                stage="plan_intent_contract",
                system_prompt=intent_sys,
            )
            if resp.error:
                last_intent_err = f"intent provider error: {resp.error}"
                intent_fb = last_intent_err
                recorder.attach_last_verifier_outcome(status="provider_error", feedback=intent_fb, stage="plan_intent_contract")
                continue
            try:
                raw_obj = json.loads(extract_json(resp.text))
                candidate = IntentContract.from_raw(raw_obj, source_nl=nl_spec, default_title=fallback_title)
            except Exception as exc:  # noqa: BLE001
                last_intent_err = f"invalid IntentContract JSON: {exc}"
                intent_fb = last_intent_err
                recorder.attach_last_verifier_outcome(status="parse_error", feedback=intent_fb, stage="plan_intent_contract")
                continue

            candidate.contract = ensure_implication_non_vacuous(candidate.contract, client=client)
            sanity = validate_contract_sanity(
                candidate.contract,
                candidate.to_validation_context(),
                strict_entities=True,
                require_non_vacuous=True,
                client=client,
            )
            if not sanity.ok:
                last_intent_err = "; ".join(i.message for i in sanity.errors) or "contract sanity validation failed"
                intent_fb = json.dumps(sanity.as_dict(), ensure_ascii=False, indent=2)
                recorder.attach_last_verifier_outcome(status="fail", feedback=sanity.as_dict(), stage="plan_intent_contract")
                continue
            try:
                explanation = explain_contract_data(candidate.contract, client=client).as_dict()
            except Exception as exc:  # noqa: BLE001
                last_intent_err = f"contract schema/parse error: {exc}"
                intent_fb = last_intent_err
                recorder.attach_last_verifier_outcome(status="parse_error", feedback=intent_fb, stage="plan_intent_contract")
                continue

            recorder.attach_last_verifier_outcome(status="pass", feedback=sanity.as_dict(), stage="plan_intent_contract")
            if baseline_intent is not None:
                cand_diff = diff_intent_contracts(
                    baseline_intent,
                    candidate,
                    baseline_intent.contract,
                    candidate.contract,
                )
                if cand_diff.requires_user_approval and not allow_requirement_change:
                    if (replan_idx > 0 or _retry_req_diff_round0) and attempt < max(1, max_intent_rounds):
                        last_intent_err = (
                            "backtrack refused: cannot drop/weaken mandatory goals or add strengthening assumptions: "
                            + "; ".join(cand_diff.reasons)
                        )
                        intent_fb = json.dumps(
                            {
                                "error": last_intent_err,
                                "requirement_diff": cand_diff.as_dict(),
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                        recorder.attach_last_verifier_outcome(
                            status="requirement_violation",
                            feedback=cand_diff.as_dict(),
                            stage="plan_intent_contract",
                        )
                        continue
                    if unattended:
                        raise ValueError(
                            "Unattended planning/revision refused requirement weakening or strengthening assumption: "
                            + "; ".join(cand_diff.reasons)
                        )
                    requirement_diff_result = cand_diff
                    needs_reapproval = True
                else:
                    requirement_diff_result = cand_diff
                    needs_reapproval = False
            elif replan_idx == 0:
                baseline_intent = copy.deepcopy(candidate)
            intent = candidate
            break

        if intent is None:
            raise RuntimeError(f"Plan Step 1 failed after {max_intent_rounds} attempts: {last_intent_err}")

        contract_path.write_text(json.dumps(intent.contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        # ---- Step 2: SCIR Design + UniPN Model Verification + LLM Causal Repair ----
        verified_scir = None
        verified_cir = None
        repaired_cir = None
        verified_tm = None
        verified_ver = None
        scir_fb: dict[str, Any] | None = None
        last_scir: dict[str, Any] | None = prev_scir_for_step2
        last_scir_err = "SCIR verification did not reach complete PASS"
        last_ver_decision: str | None = None
        repair_mode = "clean"
        rounds_used = 0
        unrealizable_reason: str | None = None

        for attempt in range(1, max(1, max_scir_rounds) + 1):
            rounds_used = attempt
            is_repair = attempt > 1
            stage_name = "plan_scir_repair" if is_repair else "plan_scir_design"
            active_prov = p_repair if is_repair else p_scir
            active_sys = repair_sys if is_repair else scir_sys

            prompt = _build_scir_user_prompt(
                nl_spec,
                intent,
                previous_scir=last_scir,
                user_revision=_user_revision if attempt == 1 and replan_idx == 0 else None,
                feedback=scir_fb,
            )
            req = CandidateRequest(
                requirements=prompt,
                contract=intent.contract,
                feedback=render_feedback(scir_fb) if scir_fb else None,
                attempt=attempt,
                previous_candidate=json.dumps(last_scir, ensure_ascii=False) if last_scir else None,
            )
            resp = _propose_traced(
                active_prov,
                req,
                recorder=recorder,
                stage=stage_name,
                system_prompt=active_sys,
            )
            if resp.error:
                last_scir_err = f"SCIR provider error: {resp.error}"
                scir_fb = {"stage": "provider", "error": resp.error}
                recorder.attach_last_verifier_outcome(status="provider_error", feedback=scir_fb, stage=stage_name)
                continue

            try:
                raw_prog = json.loads(extract_json(resp.text))
            except json.JSONDecodeError as exc:
                last_scir_err = f"SCIR JSON parse error: {exc}"
                scir_fb = {"stage": "parse", "error": last_scir_err}
                recorder.attach_last_verifier_outcome(status="parse_error", feedback=scir_fb, stage=stage_name)
                continue

            if isinstance(raw_prog, dict) and isinstance(raw_prog.get("unrealizable"), dict):
                unr = raw_prog["unrealizable"]
                recorder.attach_last_verifier_outcome(status="unrealizable", feedback=unr, stage=stage_name)
                unrealizable_reason = f"LLM reported contract/assumptions unrealizable: {unr.get('reason') or json.dumps(unr)}"
                scir_fb = {"stage": "unrealizable", "detail": unr}
                break

            if not isinstance(raw_prog, dict) or "modules" not in raw_prog:
                last_scir_err = "SCIR candidate missing 'modules' list"
                scir_fb = {"stage": "schema", "error": last_scir_err}
                recorder.attach_last_verifier_outcome(status="schema_error", feedback=scir_fb, stage=stage_name)
                continue

            norm_prog, _, _ = normalize_program(raw_prog)
            last_scir = norm_prog
            round_label = f"round-{attempt}" if replan_idx == 0 else f"replan-{replan_idx}-round-{attempt}"
            attempt_dir = scir_dir / round_label
            attempt_dir.mkdir(parents=True, exist_ok=True)
            cand_path = attempt_dir / "candidate.scir.json"
            cand_path.write_text(json.dumps(norm_prog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

            ver = verify_model_candidate(
                client=client,
                program_dict=norm_prog,
                program_path=cand_path,
                contract_path=contract_path,
                attempt_dir=attempt_dir,
                engine="petri",
                run_summarize=not skip_explore,
                no_por=no_por,
                skip_explore=skip_explore,
            )
            last_ver_decision = ver.decision
            if ver.accepted or (skip_explore and ver.decision == "CHECK_ONLY_NO_EXPLORE"):
                recorder.attach_last_verifier_outcome(
                    status="check_only_no_explore" if skip_explore and not ver.accepted else "pass",
                    feedback={"decision": ver.decision, "states": (ver.explore_res.payload or {}).get("states_explored") if ver.explore_res else None},
                    stage=stage_name,
                )
                verified_scir = norm_prog
                verified_cir = ver.active_program
                repaired_cir = None
                verified_tm = ver.trace_map
                verified_ver = ver
                if is_repair:
                    repair_mode = "llm_repair"
                elif replan_idx > 0:
                    repair_mode = "contract_backtrack"
                break

            triage = triage_verification_failure(ver)
            if enable_deterministic_repair and triage.can_deterministic_repair:
                _rep_res, det_ver = try_deterministic_lock_repair(
                    client,
                    ver.active_cir_path,
                    contract_path,
                    attempt_dir,
                    engine="petri",
                    run_summarize=True,
                )
                if det_ver is not None and det_ver.accepted:
                    recorder.attach_last_verifier_outcome(
                        status="repaired_deterministic",
                        feedback={"triage": triage.as_dict(), "repair": "concir-backend repair solved lock_order_deadlock"},
                        stage=stage_name,
                    )
                    # Preserve SCIR intact; record CIR-level deterministic repair separately.
                    verified_scir = norm_prog
                    verified_cir = ver.active_program
                    repaired_cir = det_ver.active_program
                    verified_tm = det_ver.trace_map
                    verified_ver = det_ver
                    repair_mode = "deterministic_repair"
                    break

            if ver.check_res is not None and ver.check_res.status != "valid":
                scir_fb = (
                    {"stage": "check", "decision": ver.decision, "localization_stripped": True}
                    if strip_localization_feedback
                    else build_check_feedback(ver.check_res)
                )
                last_scir_err = f"check invalid: {scir_fb}"
            elif ver.explore_res is not None:
                if strip_localization_feedback:
                    scir_fb = {
                        "stage": "explore",
                        "outcome": ver.explore_res.outcome,
                        "decision": ver.decision,
                        "localization_stripped": True,
                    }
                else:
                    scir_fb = build_explore_feedback(ver.explore_res)
                    scir_fb["triage"] = triage.as_dict()
                last_scir_err = f"explore {ver.explore_res.outcome}: {triage.summary_note or ver.decision}"
            else:
                scir_fb = (
                    {"stage": ver.decision, "localization_stripped": True}
                    if strip_localization_feedback
                    else dict(ver.feedback or {"stage": ver.decision, "error": ver.error})
                )
                if not strip_localization_feedback:
                    scir_fb["triage"] = triage.as_dict()
                last_scir_err = str(ver.error or ver.decision)
            recorder.attach_last_verifier_outcome(status=ver.decision, feedback=scir_fb, stage=stage_name)

        if verified_scir is not None and verified_ver is not None:
            break

        if not unrealizable_reason and any(
            tok in (last_ver_decision or "") for tok in ("unknown", "unsupported", "invalid")
        ):
            raise RuntimeError(
                f"Plan Step 2 stopped with '{last_ver_decision}' (refusing Step 1 requirement-weakening backtrack): {last_scir_err}"
            )

        failure_msg = unrealizable_reason or f"Plan Step 2 failed after {max_scir_rounds} SCIR rounds: {last_scir_err}"
        if replan_idx >= eff_replan:
            raise RuntimeError(failure_msg)

        prev_intent_for_step1 = intent
        prev_scir_for_step2 = last_scir
        intent_fb = (
            "<contract_backtrack_feedback>\n"
            f"Step 2 (SCIR / UniPN) failed to satisfy the previous IntentContract: {failure_msg}\n"
            f"Last verifier feedback:\n{json.dumps(scir_fb or {}, ensure_ascii=False, indent=2)}\n"
            "Revise subtasks (`T1..Tm`) or `design_choice` assumptions so the design is realizable and deadlock-free without dropping/weakening mandatory `goals` (`G1..Gn`) or adding hidden environment/bound assumptions.\n"
            "</contract_backtrack_feedback>"
        )

    assert intent is not None and verified_scir is not None and verified_ver is not None

    proof = _build_proof_summary(verified_ver, rounds_used=rounds_used, repair_mode=repair_mode)

    # ---- Step 3: Visual Markdown Blueprint (plan.md) ----
    history = list(_revision_history or [])
    md_text = ""
    md_fb: str | None = None
    for bp_attempt in (1, 2):
        bp_prompt = _build_blueprint_user_prompt(
            nl_spec=nl_spec,
            intent=intent,
            scir=verified_scir,
            proof=proof,
            contract_explanation=explanation,
            revision_history=history,
            out_dir=str(root),
            feedback=md_fb,
        )
        bp_req = CandidateRequest(
            requirements=bp_prompt,
            contract=intent.contract,
            feedback=md_fb,
            attempt=bp_attempt,
        )
        bp_resp = _propose_traced(
            p_blueprint,
            bp_req,
            recorder=recorder,
            stage="plan_blueprint_md",
            system_prompt=blueprint_sys,
        )
        if not bp_resp.error and bp_resp.text.strip():
            cand_md = _strip_markdown_fences(bp_resp.text)
            issues = validate_plan_markdown(cand_md)
            if not issues:
                recorder.attach_last_verifier_outcome(status="pass", feedback=None, stage="plan_blueprint_md")
                md_text = cand_md + "\n"
                break
            md_fb = "; ".join(issues)
            recorder.attach_last_verifier_outcome(status="invalid_markdown", feedback=issues, stage="plan_blueprint_md")
        else:
            md_fb = bp_resp.error or "empty blueprint response"
            recorder.attach_last_verifier_outcome(status="error", feedback=md_fb, stage="plan_blueprint_md")

    if not md_text:
        md_text = render_fallback_plan_markdown(
            nl_spec=nl_spec,
            intent=intent,
            scir=verified_scir,
            proof=proof,
            contract_explanation=explanation,
            revision_history=history,
            plan_dir=str(root),
        )

    if unattended and approve and needs_reapproval:
        raise ValueError("Cannot approve a PlanBundle with pending requirement changes in unattended mode")
    effective_approved = (
        bool(approve)
        and not skip_explore
        and not needs_reapproval
        and str(proof.status).upper() == "PASS"
        and bool(proof.complete)
    )
    resolved_task_id = _task_identity_id or _canonical_json_hash(
        {
            "nl_spec": nl_spec,
            "initial_goals": [g.as_dict() for g in (baseline_intent or intent).goals],
        }
    )[:16]
    if effective_approved:
        resolved_auth_intent = intent.as_dict()
        if unattended:
            resolved_approval_source = (
                _approval_source
                if (_approval_source and _approval_source != "user_explicit")
                else "automated_preserving"
            )
            resolved_approved_by = _approved_by if (_approved_by and _approved_by != "user") else "pipeline"
        else:
            resolved_approval_source = _approval_source or "user_explicit"
            resolved_approved_by = _approved_by or "user"
    else:
        resolved_auth_intent = (
            baseline_intent.as_dict()
            if baseline_intent is not None
            else intent.as_dict()
        )
        resolved_approval_source = None
        resolved_approved_by = None

    bundle = PlanBundle(
        title=intent.title,
        nl_spec=nl_spec,
        intent=intent,
        contract=intent.contract,
        scir=verified_scir,
        lowered_cir=verified_cir,
        repaired_cir=repaired_cir,
        trace_map=verified_tm,
        proof_summary=proof,
        plan_md=md_text,
        plan_hash="",
        approved=effective_approved,
        needs_plan_reapproval=needs_reapproval,
        needs_reverification=False,
        requirement_diff=requirement_diff_result.as_dict() if requirement_diff_result is not None else None,
        plan_schema_version=2,
        revision_history=history,
        approval_source=resolved_approval_source,
        approved_by=resolved_approved_by,
        task_identity_id=resolved_task_id,
        previous_plan_hash=_previous_plan_hash,
        authorized_intent=resolved_auth_intent,
        verification_config=ver_config,
        contract_explanation=explanation,
        llm_trace_dir=str(trace_dir),
    )
    bundle.plan_hash = bundle.compute_hash()
    bundle.save(root)
    return bundle


def _build_proof_summary(
    verified_ver: Any,
    *,
    rounds_used: int = 1,
    repair_mode: str = "clean",
) -> ProofSummary:
    if verified_ver.decision == "CHECK_ONLY_NO_EXPLORE":
        sum_payload = (verified_ver.summarize_res.payload or {}) if verified_ver.summarize_res else {}
        lock_edges: list[dict[str, Any]] = []
        for mod in sum_payload.get("modules") or []:
            if isinstance(mod, dict):
                lock_edges.extend(mod.get("lock_order_edges") or [])
        return ProofSummary(
            status="CHECK_ONLY_NO_EXPLORE",
            complete=False,
            states_explored=0,
            transitions_explored=0,
            por_enabled=None,
            por_pruned_edges=None,
            por_disabled_reason="skip_explore=True",
            truncated=False,
            truncation_reason="explore_skipped",
            frontier_state_count=0,
            properties=[],
            lock_order_edges=lock_edges,
            cross_module_lock_cycle=bool(sum_payload.get("cross_module_lock_cycle", False)),
            scir_rounds=rounds_used,
            repair_mode=repair_mode,
        )
    exp_payload = (verified_ver.explore_res.payload or {}) if verified_ver.explore_res else {}
    sum_payload = (verified_ver.summarize_res.payload or {}) if verified_ver.summarize_res else {}
    lock_edges: list[dict[str, Any]] = []
    for mod in sum_payload.get("modules") or []:
        if isinstance(mod, dict):
            lock_edges.extend(mod.get("lock_order_edges") or [])

    return ProofSummary(
        status=str(exp_payload.get("outcome") or "PASS"),
        complete=bool(exp_payload.get("complete", False)),
        states_explored=exp_payload.get("states_explored"),
        transitions_explored=exp_payload.get("transitions_explored"),
        por_enabled=exp_payload.get("por_effective", exp_payload.get("por_enabled")),
        por_pruned_edges=exp_payload.get("por_pruned_transitions", exp_payload.get("por_pruned_edges")),
        por_disabled_reason=exp_payload.get("por_disabled_reason"),
        truncated=bool(exp_payload.get("truncated", False)),
        truncation_reason=exp_payload.get("truncation_reason"),
        frontier_state_count=int(exp_payload.get("frontier_state_count") or 0),
        properties=list(exp_payload.get("properties") or []),
        lock_order_edges=lock_edges,
        cross_module_lock_cycle=bool(sum_payload.get("cross_module_lock_cycle", False)),
        scir_rounds=rounds_used,
        repair_mode=repair_mode,
    )


def reverify_plan_bundle(
    plan: PlanBundle | Path | str,
    *,
    client: ConcirClient,
    out_dir: Path | str | None = None,
    no_por: bool | None = None,
) -> PlanBundle:
    """Re-verify a migrated or unverified PlanBundle using real ConcirClient before approval."""
    bundle = plan if isinstance(plan, PlanBundle) else PlanBundle.load(plan)
    if int(bundle.plan_schema_version) < 2:
        raise ValueError(
            "PlanBundle schema v1 must be migrated with migrate_legacy_plan_bundle() before re-verification"
        )
    target_dir = (
        Path(out_dir).expanduser().resolve()
        if out_dir is not None
        else (
            Path(bundle.out_dir).resolve()
            if bundle.out_dir
            else (Path(bundle.plan_bundle_path).parent.resolve() if bundle.plan_bundle_path else None)
        )
    )
    if target_dir is None:
        raise ValueError("reverify_plan_bundle requires out_dir or bundle.out_dir")
    target_dir.mkdir(parents=True, exist_ok=True)

    norm_contract = ensure_implication_non_vacuous(bundle.contract, client=client)
    bundle.contract = norm_contract
    bundle.intent.contract = copy.deepcopy(norm_contract)

    sanity = validate_contract_sanity(
        bundle.contract,
        bundle.intent.to_validation_context(),
        strict_entities=True,
        require_non_vacuous=True,
        client=client,
    )
    if not sanity.ok:
        msg = "; ".join(i.message for i in sanity.errors) or "contract sanity validation failed"
        raise ValueError(f"PlanBundle contract failed validation during re-verification: {msg}")
    explanation = explain_contract_data(bundle.contract, client=client).as_dict()
    if bundle.plan_md.strip():
        md_issues = validate_plan_markdown(bundle.plan_md)
        if md_issues:
            raise ValueError("PlanBundle plan.md failed validation: " + "; ".join(md_issues))

    eff_no_por = (
        bool((bundle.verification_config or {}).get("no_por", False))
        if no_por is None
        else bool(no_por)
    )
    attempt_dir = target_dir / "reverify"
    attempt_dir.mkdir(parents=True, exist_ok=True)
    contract_path = target_dir / "contract.json"
    contract_path.write_text(json.dumps(bundle.contract, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    norm_prog, _, _ = normalize_program(bundle.scir)
    cand_path = attempt_dir / "candidate.scir.json"
    cand_path.write_text(json.dumps(norm_prog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    ver = verify_model_candidate(
        client=client,
        program_dict=norm_prog,
        program_path=cand_path,
        contract_path=contract_path,
        attempt_dir=attempt_dir,
        engine="petri",
        run_summarize=True,
        no_por=eff_no_por,
    )
    if not ver.accepted:
        bundle.approved = False
        bundle.needs_reverification = True
        bundle.lowered_cir = None
        bundle.repaired_cir = None
        bundle.trace_map = None
        bundle.proof_summary = _build_proof_summary(ver, rounds_used=1, repair_mode="reverify_failed")
        if str(bundle.proof_summary.status).upper() == "PASS":
            bundle.proof_summary.status = "FAIL"
            bundle.proof_summary.complete = False
        bundle.plan_hash = bundle.compute_hash()
        bundle.save(target_dir)
        raise ValueError(f"PlanBundle re-verification failed: decision={ver.decision}")

    bundle.previous_plan_hash = bundle.plan_hash or bundle.previous_plan_hash
    bundle.scir = norm_prog
    bundle.lowered_cir = copy.deepcopy(ver.active_program)
    bundle.repaired_cir = None
    bundle.trace_map = copy.deepcopy(ver.trace_map)
    bundle.proof_summary = _build_proof_summary(ver, rounds_used=1, repair_mode="reverified")
    bundle.contract_explanation = explanation
    bundle.verification_config = {
        **(bundle.verification_config or {}),
        "no_por": eff_no_por,
    }
    bundle.needs_reverification = False
    bundle.approved = False
    bundle.plan_hash = bundle.compute_hash()
    bundle.save(target_dir)
    return bundle


def revise_plan(
    plan: PlanBundle | Path | str,
    user_feedback: str,
    *,
    client: ConcirClient,
    out_dir: Path | str | None = None,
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
    allow_requirement_change: bool = False,
    unattended: bool = False,
    approval_source: str | None = None,
    approved_by: str | None = None,
) -> PlanBundle:
    """Apply natural-language revision feedback onto an existing PlanBundle and re-verify via UniPN."""
    if unattended and allow_requirement_change:
        raise ValueError(
            "Conflicting configuration: unattended=True cannot be combined with allow_requirement_change=True"
        )
    prev = plan if isinstance(plan, PlanBundle) else PlanBundle.load(plan)
    if int(prev.plan_schema_version) >= 2:
        if not prev.plan_hash or prev.plan_hash != prev.compute_hash():
            raise ValueError(
                "PlanBundle integrity hash mismatch; refusing revision on tampered or unhashed bundle"
            )
    target_dir = Path(out_dir).expanduser().resolve() if out_dir is not None else Path(prev.out_dir or ".").resolve()
    history = [*prev.revision_history, user_feedback.strip()]
    auth_raw = prev.authorized_intent if isinstance(prev.authorized_intent, dict) else None
    auth_intent = (
        IntentContract.from_raw(auth_raw, source_nl=prev.nl_spec, default_title=prev.title)
        if auth_raw is not None
        else prev.intent
    )
    return create_plan(
        prev.nl_spec,
        client=client,
        out_dir=target_dir,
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
        unattended=unattended,
        _previous_intent=prev.intent,
        _previous_scir=prev.scir,
        _authorized_intent=auth_intent,
        _task_identity_id=prev.task_identity_id,
        _previous_plan_hash=prev.plan_hash or None,
        _approval_source=approval_source,
        _approved_by=approved_by,
        _user_revision=user_feedback.strip(),
        _revision_history=history,
    )


def approve_plan(
    plan: PlanBundle | Path | str,
    *,
    acknowledge_requirement_change: bool = False,
    approval_source: str = "user_explicit",
    approved_by: str | None = "user",
) -> PlanBundle:
    """Mark a verified schema-v2 PlanBundle as user-approved on disk before Safe Rust codegen."""
    bundle = plan if isinstance(plan, PlanBundle) else PlanBundle.load(plan)
    if int(bundle.plan_schema_version) < 2:
        raise ValueError(
            "PlanBundle schema v1 cannot be approved directly; run migrate_legacy_plan_bundle() and re-verify first"
        )
    if bundle.needs_reverification:
        raise ValueError(
            "PlanBundle requires re-verification via reverify_plan_bundle() before approval"
        )
    if not bundle.plan_hash:
        raise ValueError("PlanBundle is missing plan_hash and cannot be approved")
    expected_hash = bundle.compute_hash()
    if bundle.plan_hash != expected_hash:
        raise ValueError(
            f"PlanBundle hash mismatch (stored={bundle.plan_hash[:12]}..., expected={expected_hash[:12]}...)"
        )
    if bundle.effective_cir() is None:
        raise ValueError("PlanBundle is missing lowered_cir/repaired_cir and cannot be approved")
    if str(bundle.proof_summary.status).upper() != "PASS" or not bundle.proof_summary.complete:
        raise ValueError(
            f"PlanBundle proof_summary is not complete PASS (status={bundle.proof_summary.status}, complete={bundle.proof_summary.complete})"
        )
    if bundle.needs_plan_reapproval and not acknowledge_requirement_change:
        raise ValueError(
            "PlanBundle has unacknowledged requirement changes (needs_plan_reapproval=True); inspect requirement_diff and pass acknowledge_requirement_change=True to approve"
        )
    if acknowledge_requirement_change:
        bundle.needs_plan_reapproval = False
        bundle.authorized_intent = bundle.intent.as_dict()
        bundle.plan_hash = bundle.compute_hash()
    elif bundle.authorized_intent is None:
        bundle.authorized_intent = bundle.intent.as_dict()
        bundle.plan_hash = bundle.compute_hash()
    bundle.approved = True
    bundle.approval_source = str(approval_source or "user_explicit")
    bundle.approved_by = approved_by
    target_dir = bundle.out_dir or (
        str(Path(bundle.plan_bundle_path).parent) if bundle.plan_bundle_path else None
    )
    if target_dir is None:
        raise ValueError("PlanBundle has no out_dir to persist approval")
    bundle.save(target_dir)
    return bundle
