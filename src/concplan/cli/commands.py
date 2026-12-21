"""CLI command execution dispatch for ``concplan`` (v9 Dual-Track FSM Workflow)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ..code_verify import (
    AstHolePurityPlugin,
    CompositeStaticVerifier,
    O3DataGuardPlugin,
    SpnMirRefinementPlugin,
)
from ..core.client import ConcirClient
from ..core.engine import ConcVerifyEngine
from ..core.env import load_dotenv
from ..core.examples import examples_summary, load_example
from ..core.json_utils import write_json
from ..core.llm import LlmClient, create_llm_client, default_base_url
from ..core.models import ModelConfig
from ..core.providers import CandidateProvider, ScriptedProvider
from ..planning import PlanBundle, approve_plan
from ..workflow import (
    build_plan_workflow,
    resume_workflow,
    revise_plan_workflow,
    run_code_first_workflow,
    run_e2e_pipeline,
    run_plan_workflow,
)
from .parser import build_parser


def _read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _result_failure(result) -> dict[str, Any]:
    return {
        "status": result.status,
        "kind": result.kind,
        "exit_code": result.exit_code,
        "error": result.error,
        "stderr": result.stderr,
    }


def _emit(result) -> int:
    payload = result.payload if result.payload is not None else _result_failure(result)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    if result.kind == "semantic":
        return int(result.exit_code or 0)
    return 2


def _resolve_nl_spec(args: argparse.Namespace) -> str | None:
    if getattr(args, "nl_file", None):
        return Path(args.nl_file).read_text(encoding="utf-8")
    if getattr(args, "nl_spec", None):
        return str(args.nl_spec)
    if getattr(args, "example", None):
        ex = load_example(args.example, examples_dir=getattr(args, "examples_dir", None))
        return ex.load_spec_text()
    return None


def _build_model_and_client(args: argparse.Namespace) -> tuple[ModelConfig | None, LlmClient | None]:
    if args.provider == "scripted":
        return None, None
    default_models = {"deepseek": "deepseek-chat", "qwen": "qwen-plus"}
    default_env_keys = {"deepseek": "DEEPSEEK_API_KEY", "qwen": "DASHSCOPE_API_KEY"}
    cfg = ModelConfig(
        name=args.provider,
        provider=args.provider,
        model_id=args.model or default_models.get(args.provider, args.provider),
        api_key_env=args.api_key_env or default_env_keys.get(args.provider, "OPENAI_API_KEY"),
        base_url=args.base_url or default_base_url(args.provider),
    )
    return cfg, create_llm_client(cfg, timeout=args.llm_timeout)


def _load_script_provider(script_path: str | None) -> CandidateProvider | None:
    if not script_path:
        return None
    raw = _read_json(script_path)
    if not isinstance(raw, list):
        raise ValueError(f"script JSON must be a list of {{'text': ...}} entries: {script_path}")
    return ScriptedProvider(raw)


def _plan_summary_payload(bundle: PlanBundle) -> dict[str, Any]:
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
        "revision_history": list(bundle.revision_history),
    }


def _build_static_verifier(args: argparse.Namespace, client: ConcirClient) -> CompositeStaticVerifier:
    plugins = [AstHolePurityPlugin(), O3DataGuardPlugin()]
    if not args.ast_only:
        plugins.append(
            SpnMirRefinementPlugin(
                client=client,
                spn_binary=args.spn_binary,
                modular=args.modular_refinement,
                focus_modules=args.focus_module,
                solver=getattr(args, "solver", "auto"),
                require_init=bool(getattr(args, "require_init", False)),
            )
        )
    return CompositeStaticVerifier(plugins)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[3]
    load_dotenv(repo_root / ".env")

    try:
        if args.command == "list-examples":
            print(json.dumps(examples_summary(args.examples_dir), ensure_ascii=False, indent=2))
            return 0

        if args.command == "mcp":
            from ..mcp.server import create_server

            server = create_server(
                workdir=args.workdir or (Path(args.out) / "mcp"),
                concir_binary=args.binary if Path(args.binary).is_file() else None,
                spn_binary=args.spn_binary,
                timeout=args.timeout,
            )
            if args.list_tools:
                print(json.dumps(server.describe(), ensure_ascii=False, indent=2))
                return 0
            server.serve_stdio()
            return 0

        if args.command == "analyze":
            engine = ConcVerifyEngine(
                binary=args.binary if Path(args.binary).is_file() else None,
                workdir=Path(args.out) / "engine",
                timeout=args.timeout,
            )
            res = run_code_first_workflow(
                args.crate_dir,
                out_dir=args.out,
                contract=args.contract,
                codegen_map=args.codegen_map,
                engine=engine,
                solver=args.solver,
                require_init=args.require_init,
                max_rounds=args.max_rounds,
            )
            payload = res.as_dict()
            if args.report:
                write_json(args.report, payload)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            if res.status == "verified":
                return 0
            if res.status == "unknown":
                return 3
            return 1

        if args.command == "resume":
            engine = ConcVerifyEngine(
                binary=args.binary if Path(args.binary).is_file() else None,
                workdir=Path(args.run_dir) / "engine",
                timeout=args.timeout,
            )
            resume_kwargs: dict[str, Any] = {
                "engine": engine,
                "approve": bool(args.approve),
            }
            if args.solver is not None:
                resume_kwargs["solver"] = args.solver
            if args.require_init is not None:
                resume_kwargs["require_init"] = bool(args.require_init)
            if args.provider in ("deepseek", "qwen"):
                model_cfg, llm_client = _build_model_and_client(args)
                resume_kwargs["model_config"] = model_cfg
                resume_kwargs["llm_client"] = llm_client
            fallback_script = _load_script_provider(args.script)
            hole_prov = _load_script_provider(args.hole_script) or fallback_script
            patch_prov = _load_script_provider(args.patch_script) or fallback_script
            if hole_prov is not None:
                resume_kwargs["hole_provider"] = hole_prov
            if patch_prov is not None:
                resume_kwargs["patch_provider"] = patch_prov
            res = resume_workflow(args.run_dir, **resume_kwargs)
            payload = res.as_dict()
            if args.report:
                write_json(args.report, payload)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            if res.status == "verified":
                return 0
            if res.status in ("unknown", "waiting_approval", "needs_plan_reapproval"):
                return 3
            return 1

        client = ConcirClient(args.binary, workdir=args.out, timeout=args.timeout)

        # ---- Backend pass-throughs ----
        if args.command == "check":
            return _emit(client.check(args.program))
        if args.command == "support":
            return _emit(client.support(args.program))
        if args.command == "explore":
            return _emit(client.explore(args.program, args.contract, args.engine, no_por=args.no_por))
        if args.command == "lower":
            return _emit(client.lower(args.program, out_path=args.output, trace_map_path=args.trace_map))
        if args.command == "summarize":
            return _emit(client.summarize(args.program, module=args.module, out_path=args.output))
        if args.command == "verify-refinement":
            return _emit(client.verify_refinement(
                args.spec,
                args.impl_net,
                contract_path=args.contract,
                codegen_map_path=args.codegen_map,
                module=args.module,
                project_dir=args.project_dir,
                solver=args.solver,
                require_init=args.require_init,
                out_path=args.output,
            ))
        if args.command == "validate-contract":
            return _emit(client.validate_contract(
                args.contract,
                requirements=args.requirements,
                strict_entities=not args.no_strict_entities,
                require_non_vacuous=not args.no_require_non_vacuous,
                normalize=args.normalize,
                out_path=args.output,
            ))
        if args.command == "explain-contract":
            return _emit(client.explain_contract(args.contract, out_path=args.output))
        if args.command == "repair":
            return _emit(client.repair(
                args.program,
                args.contract,
                strategy=args.strategy,
                candidate_budget=args.candidate_budget,
                verification_budget=args.verification_budget,
                max_depth=args.max_depth,
                max_total_edits=args.max_total_edits,
            ))

        # ---- Track B Verified Plan Mode ----
        if args.command in ("plan", "revise"):
            model_cfg, llm_client = _build_model_and_client(args)
            fallback_script = _load_script_provider(args.script) if args.provider == "scripted" else None
            intent_prov = _load_script_provider(args.intent_script) or fallback_script
            scir_prov = _load_script_provider(args.scir_script) or fallback_script
            repair_prov = _load_script_provider(args.repair_script) or scir_prov
            blueprint_prov = _load_script_provider(args.blueprint_script) or fallback_script

            wf_res = None
            if args.command == "revise":
                wf_res = revise_plan_workflow(
                    args.from_plan,
                    args.feedback,
                    client=client,
                    out_dir=args.out if args.out != str(Path.cwd() / "concplan-out") else None,
                    llm_client=llm_client,
                    model_config=model_cfg,
                    intent_provider=intent_prov,
                    scir_provider=scir_prov,
                    repair_provider=repair_prov,
                    blueprint_provider=blueprint_prov,
                    max_intent_rounds=args.max_intent_rounds,
                    max_scir_rounds=args.max_scir_rounds,
                    no_por=args.no_por,
                    approve=args.approve,
                )
                assert wf_res.plan_bundle is not None
                bundle = wf_res.plan_bundle
            elif args.from_plan:
                if args.revise:
                    wf_res = revise_plan_workflow(
                        args.from_plan,
                        args.revise,
                        client=client,
                        out_dir=args.out if args.out != str(Path.cwd() / "concplan-out") else None,
                        llm_client=llm_client,
                        model_config=model_cfg,
                        intent_provider=intent_prov,
                        scir_provider=scir_prov,
                        repair_provider=repair_prov,
                        blueprint_provider=blueprint_prov,
                        max_intent_rounds=args.max_intent_rounds,
                        max_scir_rounds=args.max_scir_rounds,
                        no_por=args.no_por,
                        approve=args.approve,
                    )
                    assert wf_res.plan_bundle is not None
                    bundle = wf_res.plan_bundle
                elif args.approve:
                    bundle = approve_plan(args.from_plan)
                else:
                    bundle = PlanBundle.load(args.from_plan)
            else:
                nl_text = _resolve_nl_spec(args)
                if not nl_text:
                    raise ValueError("provide --nl-spec, --nl-file, --example, or --from")
                wf_res = run_plan_workflow(
                    nl_text,
                    client=client,
                    out_dir=args.out,
                    llm_client=llm_client,
                    model_config=model_cfg,
                    intent_provider=intent_prov,
                    scir_provider=scir_prov,
                    repair_provider=repair_prov,
                    blueprint_provider=blueprint_prov,
                    max_intent_rounds=args.max_intent_rounds,
                    max_scir_rounds=args.max_scir_rounds,
                    no_por=args.no_por,
                    enable_deterministic_repair=not args.no_deterministic_repair,
                    approve=args.approve,
                )
                assert wf_res.plan_bundle is not None
                bundle = wf_res.plan_bundle

            if args.command == "plan" and args.interactive:
                while not bundle.approved:
                    print(bundle.plan_md, file=sys.stderr)
                    try:
                        reply = input("Plan review [approve | revise feedback | quit]: ").strip()
                    except EOFError:
                        break
                    if not reply or reply.lower() in ("q", "quit", "exit"):
                        break
                    if reply.lower() in ("a", "approve", "yes"):
                        bundle = approve_plan(bundle)
                        break
                    wf_res = revise_plan_workflow(
                        bundle.out_dir or args.out,
                        reply,
                        client=client,
                        llm_client=llm_client,
                        model_config=model_cfg,
                        intent_provider=intent_prov,
                        scir_provider=scir_prov,
                        repair_provider=repair_prov,
                        blueprint_provider=blueprint_prov,
                        max_intent_rounds=args.max_intent_rounds,
                        max_scir_rounds=args.max_scir_rounds,
                        no_por=args.no_por,
                        approve=False,
                    )
                    assert wf_res.plan_bundle is not None
                    bundle = wf_res.plan_bundle

            payload = _plan_summary_payload(bundle)
            if wf_res is not None:
                payload["workflow_state"] = wf_res.state
                payload["state_path"] = wf_res.state_path
                payload["ledger_path"] = wf_res.ledger_path
            if args.report:
                write_json(args.report, payload)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return 0 if bundle.proof_summary.complete else 1

        if args.command == "build":
            model_cfg, llm_client = _build_model_and_client(args)
            fallback_script = _load_script_provider(args.script) if args.provider == "scripted" else None
            hole_prov = _load_script_provider(args.hole_script) or fallback_script
            verifier = _build_static_verifier(args, client)
            wf_res = build_plan_workflow(
                args.plan,
                client=client,
                out_dir=args.out if args.out != str(Path.cwd() / "concplan-out") else None,
                llm_client=llm_client,
                model_config=model_cfg,
                hole_provider=hole_prov,
                static_verifier=verifier,
                max_hole_rounds=args.max_hole_rounds,
                max_escalations=args.max_escalations,
                require_approval=True,
                approve=args.approve,
                auto_escalate_replan=args.auto_escalate_replan,
                modular_refinement=args.modular_refinement,
                focus_modules=args.focus_module,
                taskwise=False if args.monolithic_fill else None,
                solver=args.solver,
                require_init=args.require_init,
            )
            if wf_res.build_result is not None:
                payload = wf_res.build_result.as_dict()
                payload["workflow_state"] = wf_res.state
                payload["state_path"] = wf_res.state_path
                payload["ledger_path"] = wf_res.ledger_path
                status = wf_res.build_result.status
            else:
                payload = {
                    "status": "failed",
                    "ok": False,
                    "workflow_state": wf_res.state,
                    "state_path": wf_res.state_path,
                    "ledger_path": wf_res.ledger_path,
                    "error": wf_res.error,
                }
                status = "failed"
            if args.report:
                write_json(args.report, payload)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            if status == "verified":
                return 0
            if status in ("unknown", "needs_plan_reapproval"):
                return 3
            return 1

        if args.command == "e2e":
            model_cfg, llm_client = _build_model_and_client(args)
            fallback_script = _load_script_provider(args.script) if args.provider == "scripted" else None
            intent_prov = _load_script_provider(args.intent_script) or fallback_script
            scir_prov = _load_script_provider(args.scir_script) or fallback_script
            repair_prov = _load_script_provider(args.repair_script) or scir_prov
            blueprint_prov = _load_script_provider(args.blueprint_script) or fallback_script
            hole_prov = _load_script_provider(args.hole_script) or fallback_script
            verifier = _build_static_verifier(args, client)

            nl_text = _resolve_nl_spec(args)
            contract = _read_json(args.contract) if args.contract else None
            if contract is None and not nl_text:
                raise ValueError("provide --nl-spec, --nl-file, or --example (or --contract for low-level mode)")

            result = run_e2e_pipeline(
                requirements=nl_text,
                contract=contract,
                client=client,
                cir_provider=scir_prov,
                hole_provider=hole_prov,
                out_dir=args.out,
                static_verifier=verifier,
                max_cir_rounds=args.max_cir_rounds,
                max_hole_rounds=args.max_hole_rounds,
                max_escalations=args.max_escalations,
                engine=args.engine,
                initial_program=args.initial_program,
                nl_spec=nl_text,
                llm_client=llm_client,
                model_config=model_cfg,
                intent_provider=intent_prov,
                scir_provider=scir_prov,
                repair_provider=repair_prov,
                blueprint_provider=blueprint_prov,
                modular_refinement=args.modular_refinement,
                focus_modules=args.focus_module,
                codegen_mode="anchor",
                no_por=args.no_por,
                taskwise=False if args.monolithic_fill else None,
            )
            payload = result.as_dict()
            if args.report:
                write_json(args.report, payload)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            if result.status == "verified":
                return 0
            if result.status in ("unknown", "needs_plan_reapproval"):
                return 3
            return 1

    except (FileNotFoundError, KeyError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2

    return 2
