"""MCP tool handlers for v8 Verified Plan Mode, contracts, and SCIR/CIR verification."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from ..core.llm import create_llm_client, default_base_url
from ..core.models import ModelConfig
from ..core.prompts import build_check_feedback, build_explore_feedback
from ..core.toolchain import find_concir_backend, find_lockbud, find_spn, find_concverify, find_concverify_mir
from ..formalize import (
    ensure_implication_non_vacuous,
    explain_contract_data,
    validate_contract_sanity,
)
from ..pipeline.e2e import build_approved_plan
from ..pipeline.examples import examples_summary, load_example
from ..planning import PlanBundle, create_plan, revise_plan
from .protocol import ToolSpec
from .workspace import JSON_OR_PATH_SCHEMA, McpWorkspace, result_meta


def _mcp_llm_from_args(args: dict[str, Any]) -> tuple[ModelConfig, Any]:
    provider = str(args.get("provider") or "deepseek")
    default_models = {"deepseek": "deepseek-chat", "qwen": "qwen-plus"}
    default_keys = {"deepseek": "DEEPSEEK_API_KEY", "qwen": "DASHSCOPE_API_KEY"}
    cfg = ModelConfig(
        name=provider,
        provider=provider,
        model_id=str(args.get("model") or default_models.get(provider, provider)),
        api_key_env=str(args.get("api_key_env") or default_keys.get(provider, "OPENAI_API_KEY")),
        base_url=str(args.get("base_url") or default_base_url(provider)),
    )
    return cfg, create_llm_client(cfg)


def build_model_tool_specs(ws: McpWorkspace) -> list[ToolSpec]:
    """Build v8 Plan Mode + contract + concurrency model MCP tools."""

    def handle_toolchain_status(args: dict[str, Any]) -> dict[str, Any]:
        del args
        concir = find_concir_backend(ws.concir_binary)
        spn = find_spn(ws.spn_binary)
        lockbud = find_lockbud(ws.lockbud_binary)
        solver = os.getenv("CONCVERIFY_SMT_SOLVER")
        resolved = shutil.which(solver) if solver else shutil.which("z3") or shutil.which("cvc5")

        def status(path):
            return {"available": bool(path), "path": str(path) if path else None}

        return {
            "concverify": status(find_concverify(ws.concir_binary)),
            "concverify_mir": status(find_concverify_mir(ws.spn_binary)),
            "smt_solver": status(resolved),
            "workdir": str(ws.workdir),
            "concir_backend": {"available": concir is not None, "path": str(concir) if concir is not None else None},
            "spn": {"available": spn is not None, "path": str(spn) if spn is not None else None},
            "lockbud": {"available": lockbud is not None, "path": str(lockbud) if lockbud is not None else None},
        }

    def handle_list_examples(args: dict[str, Any]) -> dict[str, Any]:
        examples_dir = args.get("examples_dir")
        example_id = args.get("example_id")
        if example_id:
            ex = load_example(str(example_id), examples_dir=examples_dir)
            summary = ex.as_summary()
            summary["spec_md"] = ex.load_spec_text()
            return summary
        return examples_summary(examples_dir)

    def handle_plan(args: dict[str, Any]) -> dict[str, Any]:
        nl_spec = args.get("nl_spec")
        if not nl_spec and args.get("example_id"):
            ex = load_example(str(args["example_id"]), examples_dir=args.get("examples_dir"))
            nl_spec = ex.load_spec_text()
        if not nl_spec:
            raise ValueError("provide 'nl_spec' or 'example_id'")
        out_dir = Path(str(args["out_dir"])).expanduser().resolve() if args.get("out_dir") else ws.new_call_dir("plan")
        cfg, llm = _mcp_llm_from_args(args)
        bundle = create_plan(
            str(nl_spec),
            client=ws.client(),
            out_dir=out_dir,
            llm_client=llm,
            model_config=cfg,
            max_intent_rounds=int(args.get("max_intent_rounds", 3)),
            max_scir_rounds=int(args.get("max_scir_rounds", 4)),
            no_por=bool(args.get("no_por", False)),
            approve=bool(args.get("approve", False)),
            unattended=bool(args.get("unattended", not bool(args.get("user_confirmed", False)))),
        )
        return {
            "schema": bundle.schema,
            "plan_schema_version": bundle.plan_schema_version,
            "title": bundle.title,
            "approved": bundle.approved,
            "approval_source": bundle.approval_source,
            "approved_by": bundle.approved_by,
            "task_identity_id": bundle.task_identity_id,
            "needs_plan_reapproval": bundle.needs_plan_reapproval,
            "needs_reverification": bundle.needs_reverification,
            "requirement_diff": bundle.requirement_diff,
            "plan_hash": bundle.plan_hash,
            "previous_plan_hash": bundle.previous_plan_hash,
            "plan_dir": bundle.out_dir,
            "plan_md_path": bundle.plan_md_path,
            "plan_bundle_path": bundle.plan_bundle_path,
            "llm_trace_dir": bundle.llm_trace_dir,
            "proof_summary": bundle.proof_summary.as_dict(),
            "goals": [g.as_dict() for g in bundle.intent.goals],
            "assumptions": [a.as_dict() for a in bundle.intent.assumptions],
            "subtasks": [s.as_dict() for s in bundle.intent.subtasks],
            "plan_md": bundle.plan_md,
        }

    def handle_revise_plan(args: dict[str, Any]) -> dict[str, Any]:
        if not args.get("plan_dir"):
            raise ValueError("missing required parameter 'plan_dir'")
        if not args.get("feedback"):
            raise ValueError("missing required parameter 'feedback'")
        cfg, llm = _mcp_llm_from_args(args)
        bundle = revise_plan(
            str(args["plan_dir"]),
            str(args["feedback"]),
            client=ws.client(),
            out_dir=args.get("out_dir"),
            llm_client=llm,
            model_config=cfg,
            approve=bool(args.get("approve", False)),
            unattended=bool(args.get("unattended", not bool(args.get("user_confirmed", False)))),
        )
        return {
            "schema": bundle.schema,
            "plan_schema_version": bundle.plan_schema_version,
            "title": bundle.title,
            "approved": bundle.approved,
            "approval_source": bundle.approval_source,
            "approved_by": bundle.approved_by,
            "task_identity_id": bundle.task_identity_id,
            "needs_plan_reapproval": bundle.needs_plan_reapproval,
            "needs_reverification": bundle.needs_reverification,
            "requirement_diff": bundle.requirement_diff,
            "plan_hash": bundle.plan_hash,
            "previous_plan_hash": bundle.previous_plan_hash,
            "plan_dir": bundle.out_dir,
            "plan_md_path": bundle.plan_md_path,
            "llm_trace_dir": bundle.llm_trace_dir,
            "proof_summary": bundle.proof_summary.as_dict(),
            "subtasks": [s.as_dict() for s in bundle.intent.subtasks],
            "revision_history": list(bundle.revision_history),
            "plan_md": bundle.plan_md,
        }

    def handle_build_plan(args: dict[str, Any]) -> dict[str, Any]:
        if not args.get("plan_dir"):
            raise ValueError("missing required parameter 'plan_dir'")
        cfg, llm = _mcp_llm_from_args(args)
        out_dir = Path(str(args["out_dir"])).expanduser().resolve() if args.get("out_dir") else ws.new_call_dir("build")
        res = build_approved_plan(
            str(args["plan_dir"]),
            client=ws.client(),
            out_dir=out_dir,
            llm_client=llm,
            model_config=cfg,
            approve=bool(args.get("approve", False)),
            codegen_mode=str(args.get("codegen_mode") or "anchor"),
            modular_refinement=bool(args.get("modular_refinement", False)),
            run_dynamic_conform=bool(args.get("run_dynamic_conform", False)),
            taskwise=args.get("taskwise"),
        )
        return res.as_dict()

    def handle_validate_contract(args: dict[str, Any]) -> dict[str, Any]:
        if "contract" not in args:
            raise ValueError("missing required parameter 'contract'")
        raw_contract = ws.load_json_value(args["contract"], field_name="contract")
        enforce_non_vacuous = bool(args.get("enforce_non_vacuous", True))
        require_non_vacuous = bool(args.get("require_non_vacuous", True))
        strict_entities = bool(args.get("strict_entities", True))

        client = ws.client()
        contract = (
            ensure_implication_non_vacuous(raw_contract, client=client)
            if enforce_non_vacuous
            else raw_contract
        )
        validation_ctx = None
        if args.get("validation_context") is not None:
            validation_ctx = ws.load_json_value(args["validation_context"], field_name="validation_context")

        sanity = validate_contract_sanity(
            contract,
            validation_ctx,
            strict_entities=strict_entities,
            require_non_vacuous=require_non_vacuous,
            client=client,
        )
        explanation = explain_contract_data(contract, client=client)
        return {
            "ok": sanity.ok,
            "contract": contract,
            "sanity": sanity.as_dict(),
            "explanation": explanation.as_dict(),
        }

    def handle_lower_scir(args: dict[str, Any]) -> dict[str, Any]:
        if "program" not in args:
            raise ValueError("missing required parameter 'program'")
        call_dir = ws.new_call_dir("lower")
        prog_path = ws.materialize_json(args["program"], call_dir, "program.scir.json", field_name="program")
        out_path = call_dir / "lowered.cir.json"
        trace_path = call_dir / "trace_map.json"
        res = ws.client().lower(prog_path, out_path=out_path, trace_map_path=trace_path)
        lowered = json.loads(out_path.read_text(encoding="utf-8")) if out_path.is_file() else None
        trace_map = json.loads(trace_path.read_text(encoding="utf-8")) if trace_path.is_file() else None
        return {
            **result_meta(res),
            "lowered_cir_path": str(out_path) if out_path.is_file() else None,
            "trace_map_path": str(trace_path) if trace_path.is_file() else None,
            "lowered_program": lowered,
            "trace_map": trace_map,
        }

    def handle_check_model(args: dict[str, Any]) -> dict[str, Any]:
        if "program" not in args:
            raise ValueError("missing required parameter 'program'")
        call_dir = ws.new_call_dir("check")
        prog_path = ws.materialize_json(args["program"], call_dir, "program.json", field_name="program")
        chk = ws.client().check(prog_path)
        sup = ws.client().support(prog_path)
        return {
            "ok": chk.status == "valid" and sup.status in ("supported", "valid"),
            "valid": chk.status == "valid",
            "supported": sup.status in ("supported", "valid"),
            "check": chk.payload or {"status": chk.status, "error": chk.error},
            "support": sup.payload or {"status": sup.status, "error": sup.error},
            "feedback": build_check_feedback(chk) if chk.status != "valid" else None,
            "program_path": str(prog_path),
        }

    def handle_summarize_modules(args: dict[str, Any]) -> dict[str, Any]:
        if "program" not in args:
            raise ValueError("missing required parameter 'program'")
        call_dir = ws.new_call_dir("summarize")
        prog_path = ws.materialize_json(args["program"], call_dir, "program.json", field_name="program")
        out_path = call_dir / "module_summary.json"
        res = ws.client().summarize(
            prog_path,
            module=str(args["module"]) if args.get("module") else None,
            out_path=out_path,
        )
        return {
            **result_meta(res),
            "summary": res.payload,
            "summary_path": str(out_path) if out_path.is_file() else None,
        }

    def handle_explore_model(args: dict[str, Any]) -> dict[str, Any]:
        if "program" not in args:
            raise ValueError("missing required parameter 'program'")
        if "contract" not in args:
            raise ValueError("missing required parameter 'contract'")
        call_dir = ws.new_call_dir("explore")
        prog_path = ws.materialize_json(args["program"], call_dir, "program.json", field_name="program")
        contract_path = ws.materialize_json(args["contract"], call_dir, "contract.json", field_name="contract")
        engine = str(args.get("engine") or "petri")
        no_por = bool(args.get("no_por", False))
        res = ws.client().explore(prog_path, contract_path, engine=engine, no_por=no_por)
        payload = res.payload or {}
        return {
            **result_meta(res),
            "outcome": payload.get("outcome"),
            "complete": payload.get("complete"),
            "report": payload,
            "feedback": build_explore_feedback(res) if str(payload.get("outcome") or "").upper() != "PASS" else None,
            "program_path": str(prog_path),
            "contract_path": str(contract_path),
        }

    def handle_check_req(args: dict[str, Any]) -> dict[str, Any]:
        if "req_ir" not in args:
            raise ValueError("missing required parameter 'req_ir'")
        call_dir = ws.new_call_dir("check-req")
        req_path = ws.materialize_json(args["req_ir"], call_dir, "req_ir.json", field_name="req_ir")
        contract_path = None
        if args.get("contract") is not None:
            contract_path = ws.materialize_json(args["contract"], call_dir, "contract.json", field_name="contract")
        out_path = call_dir / "req_check.json"
        res = ws.client().check_req(req_path, contract=contract_path, out_path=out_path)
        payload = res.payload or {}
        return {
            **result_meta(res),
            "outcome": payload.get("outcome"),
            "complete": payload.get("complete"),
            "report": payload,
            "report_path": str(out_path) if out_path.is_file() else None,
        }

    def handle_verify_design(args: dict[str, Any]) -> dict[str, Any]:
        if "req_ir" not in args:
            raise ValueError("missing required parameter 'req_ir'")
        if "program" not in args:
            raise ValueError("missing required parameter 'program'")
        call_dir = ws.new_call_dir("verify-design")
        req_path = ws.materialize_json(args["req_ir"], call_dir, "req_ir.json", field_name="req_ir")
        prog_path = ws.materialize_json(args["program"], call_dir, "design.json", field_name="program")
        contract_path = None
        if args.get("contract") is not None:
            contract_path = ws.materialize_json(args["contract"], call_dir, "contract.json", field_name="contract")
        out_path = call_dir / "design_refinement.json"
        res = ws.client().verify_design(req_path, prog_path, contract=contract_path, out_path=out_path)
        payload = res.payload or {}
        return {
            **result_meta(res),
            "outcome": payload.get("outcome"),
            "complete": payload.get("complete"),
            "checks": payload.get("checks", {}),
            "missing_milestones": payload.get("missing_milestones", []),
            "violations": payload.get("violations", []),
            "report": payload,
            "report_path": str(out_path) if out_path.is_file() else None,
        }

    def handle_repair_model(args: dict[str, Any]) -> dict[str, Any]:
        if "program" not in args:
            raise ValueError("missing required parameter 'program'")
        if "contract" not in args:
            raise ValueError("missing required parameter 'contract'")
        call_dir = ws.new_call_dir("repair")
        prog_path = ws.materialize_json(args["program"], call_dir, "program.json", field_name="program")
        contract_path = ws.materialize_json(args["contract"], call_dir, "contract.json", field_name="contract")
        res = ws.client().repair(
            prog_path,
            contract_path,
            strategy=str(args.get("strategy") or "c"),
            candidate_budget=int(args.get("candidate_budget", 64)),
            verification_budget=int(args.get("verification_budget", 64)),
            max_depth=int(args.get("max_depth", 4)),
            max_total_edits=int(args.get("max_total_edits", 4)),
        )
        return {**result_meta(res), "report": res.payload}

    def handle_export_cvn(args: dict[str, Any]) -> dict[str, Any]:
        if "program" not in args:
            raise ValueError("missing required parameter 'program'")
        call_dir = ws.new_call_dir("export-cvn")
        prog_path = ws.materialize_json(args["program"], call_dir, "program.json", field_name="program")
        out_path = call_dir / "program.cvn.json"
        res = ws.client().export_cvn(prog_path, out_path=out_path)
        return {
            **result_meta(res),
            "cvn_path": str(out_path) if out_path.is_file() else None,
            "export": res.payload,
        }

    return [
        ToolSpec(
            name="concplan_toolchain_status",
            description="Check availability and resolved paths of concverify, concverify-mir, SMT solver (z3/cvc5), and optional external analyzers.",
            input_schema={"type": "object", "properties": {}, "additionalProperties": False},
            handler=handle_toolchain_status,
        ),
        ToolSpec(
            name="concplan_list_examples",
            description="List NL-only ConcPlanVerify examples or inspect one example's spec.md text and metadata.",
            input_schema={
                "type": "object",
                "properties": {
                    "example_id": {"type": "string", "description": "Optional example id such as 'account_transfer'."},
                    "examples_dir": {"type": "string"},
                },
                "additionalProperties": False,
            },
            handler=handle_list_examples,
        ),
        ToolSpec(
            name="concplan_plan",
            description="Run NL-Only Verified Plan Mode (NL -> IntentContract with explicit assumptions -> UniPN-verified SCIR -> plan.md).",
            input_schema={
                "type": "object",
                "properties": {
                    "nl_spec": {"type": "string", "description": "Free-form natural-language specification."},
                    "example_id": {"type": "string", "description": "Optional benchmark id under examples/."},
                    "examples_dir": {"type": "string"},
                    "out_dir": {"type": "string"},
                    "provider": {"type": "string", "enum": ["deepseek", "qwen"], "default": "deepseek"},
                    "model": {"type": "string"},
                    "approve": {"type": "boolean", "default": False},
                    "no_por": {"type": "boolean", "default": False},
                },
                "additionalProperties": False,
            },
            handler=handle_plan,
        ),
        ToolSpec(
            name="concplan_revise_plan",
            description="Revise an existing Verified PlanBundle using natural-language user feedback and re-verify via UniPN.",
            input_schema={
                "type": "object",
                "properties": {
                    "plan_dir": {"type": "string", "description": "Path to plan directory or plan_bundle.json."},
                    "feedback": {"type": "string", "description": "Natural-language changes to goals, assumptions, capacities, or synchronization."},
                    "out_dir": {"type": "string"},
                    "provider": {"type": "string", "enum": ["deepseek", "qwen"], "default": "deepseek"},
                    "model": {"type": "string"},
                    "approve": {"type": "boolean", "default": False},
                },
                "required": ["plan_dir", "feedback"],
                "additionalProperties": False,
            },
            handler=handle_revise_plan,
        ),
        ToolSpec(
            name="concplan_build_plan",
            description="Generate Safe Rust skeleton + hole fills and run O1/O2/O3 verification from an approved PlanBundle.",
            input_schema={
                "type": "object",
                "properties": {
                    "plan_dir": {"type": "string", "description": "Path to plan directory or plan_bundle.json."},
                    "out_dir": {"type": "string"},
                    "approve": {"type": "boolean", "default": False},
                    "provider": {"type": "string", "enum": ["deepseek", "qwen"], "default": "deepseek"},
                    "model": {"type": "string"},
                    "codegen_mode": {"type": "string", "enum": ["anchor", "mechanical"], "default": "anchor"},
                    "modular_refinement": {"type": "boolean", "default": False},
                    "run_dynamic_conform": {"type": "boolean", "default": False},
                    "taskwise": {"type": "boolean"},
                },
                "required": ["plan_dir"],
                "additionalProperties": False,
            },
            handler=handle_build_plan,
        ),
        ToolSpec(
            name="concplan_validate_contract",
            description="Validate contract schema, entity grounding, clause binding, non-vacuity, and deterministic NL back-translation.",
            input_schema={
                "type": "object",
                "properties": {
                    "contract": JSON_OR_PATH_SCHEMA,
                    "validation_context": JSON_OR_PATH_SCHEMA,
                    "enforce_non_vacuous": {"type": "boolean", "default": True},
                    "require_non_vacuous": {"type": "boolean", "default": True},
                    "strict_entities": {"type": "boolean", "default": True},
                },
                "required": ["contract"],
                "additionalProperties": False,
            },
            handler=handle_validate_contract,
        ),
        ToolSpec(
            name="concplan_lower_scir",
            description="Deterministically lower an SCIR structured_body program into flat CIR and a concir-trace-map/1 traceability map.",
            input_schema={
                "type": "object",
                "properties": {"program": JSON_OR_PATH_SCHEMA},
                "required": ["program"],
                "additionalProperties": False,
            },
            handler=handle_lower_scir,
        ),
        ToolSpec(
            name="concplan_check_model",
            description="Validate static well-formedness (check) and verification supportability (support) of a CIR/SCIR program.",
            input_schema={
                "type": "object",
                "properties": {"program": JSON_OR_PATH_SCHEMA},
                "required": ["program"],
                "additionalProperties": False,
            },
            handler=handle_check_model,
        ),
        ToolSpec(
            name="concplan_summarize_modules",
            description="Compute compositional module summaries and detect cross-module lock-order cycles.",
            input_schema={
                "type": "object",
                "properties": {
                    "program": JSON_OR_PATH_SCHEMA,
                    "module": {"type": "string", "description": "Optional single module name to summarize."},
                },
                "required": ["program"],
                "additionalProperties": False,
            },
            handler=handle_summarize_modules,
        ),
        ToolSpec(
            name="concplan_explore_model",
            description="Exhaustively model-check a CIR/SCIR program against a contract (classic safety/liveness + UniPN CTL/LTL with fairness and non-vacuity).",
            input_schema={
                "type": "object",
                "properties": {
                    "program": JSON_OR_PATH_SCHEMA,
                    "contract": JSON_OR_PATH_SCHEMA,
                    "engine": {"type": "string", "enum": ["petri", "interp"], "default": "petri"},
                    "no_por": {"type": "boolean", "default": False},
                },
                "required": ["program", "contract"],
                "additionalProperties": False,
            },
            handler=handle_explore_model,
        ),
        ToolSpec(
            name="concplan_check_req",
            description="Validate and explore a Requirement Net (concir-req-ir/1) for non-terminal deadlock freedom and temporal properties.",
            input_schema={
                "type": "object",
                "properties": {
                    "req_ir": JSON_OR_PATH_SCHEMA,
                    "contract": JSON_OR_PATH_SCHEMA,
                },
                "required": ["req_ir"],
                "additionalProperties": False,
            },
            handler=handle_check_req,
        ),
        ToolSpec(
            name="concplan_verify_design",
            description="Verify dual-net extension/stuttering refinement (N_req <=_ext N_code) and milestone preservation.",
            input_schema={
                "type": "object",
                "properties": {
                    "req_ir": JSON_OR_PATH_SCHEMA,
                    "program": JSON_OR_PATH_SCHEMA,
                    "contract": JSON_OR_PATH_SCHEMA,
                },
                "required": ["req_ir", "program"],
                "additionalProperties": False,
            },
            handler=handle_verify_design,
        ),
        ToolSpec(
            name="concplan_repair_model",
            description="Run concverify deterministic search-based model repair against a contract.",
            input_schema={
                "type": "object",
                "properties": {
                    "program": JSON_OR_PATH_SCHEMA,
                    "contract": JSON_OR_PATH_SCHEMA,
                    "strategy": {"type": "string", "enum": ["a", "b", "c"], "default": "c"},
                    "candidate_budget": {"type": "integer", "default": 64},
                    "verification_budget": {"type": "integer", "default": 64},
                    "max_depth": {"type": "integer", "default": 4},
                    "max_total_edits": {"type": "integer", "default": 4},
                },
                "required": ["program", "contract"],
                "additionalProperties": False,
            },
            handler=handle_repair_model,
        ),
        ToolSpec(
            name="concplan_export_cvn",
            description="Export a CIR/SCIR program to a UniPN Colored Verification Net (CvnNet) JSON + degradation report.",
            input_schema={
                "type": "object",
                "properties": {"program": JSON_OR_PATH_SCHEMA},
                "required": ["program"],
                "additionalProperties": False,
            },
            handler=handle_export_cvn,
        ),
    ]
