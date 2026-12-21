"""MCP tool handlers for Track A (code-first) and Track B Stage 3-4 (Anchor codegen, fill, verify)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..code_verify.holes import (
    codegen,
    fill_prompt,
    fn_holes_of,
    holes_of,
    list_src_rs_files,
    o3_obligations_of,
    type_holes_of,
)
from ..code_verify import (
    AstHolePurityPlugin,
    CompositeStaticVerifier,
    O3DataGuardPlugin,
    SpnMirRefinementPlugin,
    fill_holes_marked,
)
from ..core.engine import EngineResult, Verdict
from ..workflow.router import DiagnosticRouter
from .protocol import ToolSpec
from .workspace import JSON_OR_PATH_SCHEMA, McpWorkspace


def build_code_tool_specs(ws: McpWorkspace) -> list[ToolSpec]:
    """Build Track A (analyze_crate, verify_domain) and Track B Stage 3-4 MCP tools."""

    def handle_analyze_crate(args: dict[str, Any]) -> dict[str, Any]:
        if not args.get("crate_dir"):
            raise ValueError("missing required parameter 'crate_dir'")
        directory = ws.new_call_dir("analyze-crate")
        solver = str(args.get("solver") or "auto")
        require_init = bool(args.get("require_init", False))
        contract = None
        if args.get("contract") is not None:
            contract = ws.materialize_json(args["contract"], directory, "contract.json", field_name="contract")
        mapping = Path(str(args["codegen_map"])).expanduser().resolve() if args.get("codegen_map") else None

        ir_out = directory / "sync_ir.json"
        res = ws.engine().analyze_crate(
            Path(str(args["crate_dir"])),
            contract=contract,
            codegen_map=mapping,
            solver=solver,
            query_dir=directory / "queries",
            require_init=require_init,
            out_path=ir_out,
        )
        diag = DiagnosticRouter.classify(res, current_solver=solver)
        include_locations = bool(args.get("include_locations", False))
        out = dict(res.payload)
        if not include_locations:
            raw_locs = out.pop("locations", None)
            if isinstance(raw_locs, dict):
                out["locations_count"] = len(raw_locs)
            proto = out.get("protocol")
            if isinstance(proto, dict) and "locations" in proto:
                proto = dict(proto)
                proto.pop("locations", None)
                out["protocol"] = proto
        out["workdir"] = str(directory.resolve())
        if res.artifact_path and Path(res.artifact_path).is_file():
            out["sync_ir_path"] = res.artifact_path
        elif ir_out.is_file():
            out["sync_ir_path"] = str(ir_out.resolve())
        out["verdict"] = res.verdict.value
        out["complete"] = res.complete
        out["init_status"] = res.init_status
        out["diagnosis"] = diag.as_dict()
        out["next_action"] = diag.next_action
        out["prompt_feedback"] = diag.to_prompt_feedback()
        return out

    def handle_verify_domain(args: dict[str, Any]) -> dict[str, Any]:
        if "sync_ir" not in args:
            raise ValueError("missing required parameter 'sync_ir'")
        if "contract" not in args:
            raise ValueError("missing required parameter 'contract'")
        directory = ws.new_call_dir("verify-domain")
        solver = str(args.get("solver") or "auto")
        require_init = bool(args.get("require_init", False))
        ir = ws.materialize_json(args["sync_ir"], directory, "sync_ir.json", field_name="sync_ir")
        contract = ws.materialize_json(args["contract"], directory, "contract.json", field_name="contract")

        res = ws.engine().verify_domain(
            ir,
            contract,
            solver=solver,
            query_dir=directory / "queries",
            require_init=require_init,
        )
        diag = DiagnosticRouter.classify(res, current_solver=solver)
        include_locations = bool(args.get("include_locations", False))
        out = dict(res.payload)
        if not include_locations:
            raw_locs = out.pop("locations", None)
            if isinstance(raw_locs, dict):
                out["locations_count"] = len(raw_locs)
            proto = out.get("protocol")
            if isinstance(proto, dict) and "locations" in proto:
                proto = dict(proto)
                proto.pop("locations", None)
                out["protocol"] = proto
        out["workdir"] = str(directory.resolve())
        out["verdict"] = res.verdict.value
        out["complete"] = res.complete
        out["init_status"] = res.init_status
        out["diagnosis"] = diag.as_dict()
        out["next_action"] = diag.next_action
        out["prompt_feedback"] = diag.to_prompt_feedback()
        return out

    def handle_codegen_skeleton(args: dict[str, Any]) -> dict[str, Any]:
        if "program" not in args:
            raise ValueError("missing required parameter 'program'")
        call_dir = ws.new_call_dir("codegen")
        prog_path = ws.materialize_json(args["program"], call_dir, "program.json", field_name="program")
        if args.get("out_dir"):
            skel_dir = Path(str(args["out_dir"])).expanduser().resolve()
        else:
            skel_dir = call_dir / "skeleton"

        binary = ws.resolve_concir_binary()
        cg_map = codegen(prog_path, skel_dir, mode="anchor", binary=binary)
        holes = holes_of(skel_dir)
        fn_holes = fn_holes_of(skel_dir)
        type_holes = type_holes_of(skel_dir)
        o3_obligations = o3_obligations_of(skel_dir)
        files = list_src_rs_files(skel_dir)
        out: dict[str, Any] = {
            "mode": cg_map.get("mode", "anchor"),
            "program_path": str(prog_path),
            "skeleton_dir": str(skel_dir),
            "files": files,
            "holes": holes,
            "fn_holes": fn_holes,
            "type_holes": type_holes,
            "o3_obligations": o3_obligations,
            "codegen_map": cg_map,
        }
        if args.get("requirements"):
            out["fill_prompt"] = fill_prompt(skel_dir, str(args["requirements"]))
        return out

    def handle_fill_holes(args: dict[str, Any]) -> dict[str, Any]:
        if not args.get("skeleton_dir"):
            raise ValueError("missing required parameter 'skeleton_dir'")
        skel_dir = Path(str(args["skeleton_dir"])).expanduser().resolve()
        if not skel_dir.is_dir():
            raise FileNotFoundError(f"skeleton_dir does not exist: {skel_dir}")

        if args.get("filled_dir"):
            filled_dir = Path(str(args["filled_dir"])).expanduser().resolve()
        else:
            filled_dir = ws.new_call_dir("filled") / "crate"

        fills_raw = args.get("fills") or {}
        if not isinstance(fills_raw, dict):
            raise ValueError("'fills' must be an object mapping hole IDs to Rust code")
        fills = {str(k): str(v) for k, v in fills_raw.items()}

        type_fills_raw = args.get("type_fills")
        type_fills: dict[str, str] | None = None
        if type_fills_raw is not None:
            if not isinstance(type_fills_raw, dict):
                raise ValueError("'type_fills' must be an object mapping type-hole IDs to Rust code")
            type_fills = {str(k): str(v) for k, v in type_fills_raw.items()}

        info = fill_holes_marked(skel_dir, filled_dir, fills, type_fills=type_fills)
        return {
            "skeleton_dir": str(skel_dir),
            "filled_dir": str(filled_dir),
            "files": list_src_rs_files(filled_dir),
            **info,
        }

    def handle_verify_code(args: dict[str, Any]) -> dict[str, Any]:
        if not args.get("skeleton_dir"):
            raise ValueError("missing required parameter 'skeleton_dir'")
        if not args.get("filled_dir"):
            raise ValueError("missing required parameter 'filled_dir'")
        skel_dir = Path(str(args["skeleton_dir"])).expanduser().resolve()
        filled_dir = Path(str(args["filled_dir"])).expanduser().resolve()

        call_dir = ws.new_call_dir("verify-code")
        spec_path: Path | None = None
        if args.get("program") is not None:
            spec_path = ws.materialize_json(args["program"], call_dir, "spec.json", field_name="program")
        contract_path: Path | None = None
        if args.get("contract") is not None:
            contract_path = ws.materialize_json(args["contract"], call_dir, "contract.json", field_name="contract")

        cmap_path: Path | None = None
        if args.get("codegen_map_path"):
            cmap_path = Path(str(args["codegen_map_path"])).expanduser().resolve()
        elif (filled_dir / "codegen_filled.json").is_file():
            cmap_path = filled_dir / "codegen_filled.json"

        ast_only = bool(args.get("ast_only", False))
        modular = bool(args.get("modular", False))
        solver = str(args.get("solver") or "auto")
        require_init = bool(args.get("require_init", False))
        focus_modules = args.get("focus_modules")
        if focus_modules is not None:
            focus_modules = [str(m) for m in focus_modules]

        plugins: list[Any] = [AstHolePurityPlugin(), O3DataGuardPlugin()]
        if not ast_only:
            if spec_path is None:
                raise ValueError("'program' (verified CIR/SCIR spec) is required unless 'ast_only' is true")
            plugins.append(
                SpnMirRefinementPlugin(
                    concir_binary=ws.concir_binary,
                    spn_binary=ws.spn_binary,
                    timeout=ws.timeout,
                    modular=modular,
                    focus_modules=focus_modules,
                    solver=solver,
                    require_init=require_init,
                )
            )

        verifier = CompositeStaticVerifier(plugins)
        static_report = verifier.verify(
            skeleton_dir=skel_dir,
            filled_dir=filled_dir,
            spec_path=spec_path,
            contract_path=contract_path,
            codegen_map_path=cmap_path,
        )
        out = static_report.as_dict()
        checks_executed = [
            str(pr["plugin"])
            for pr in (out.get("plugin_reports") or [])
            if isinstance(pr, dict) and pr.get("plugin")
        ]
        checks_skipped: list[str] = ["spn_mir_refinement"] if ast_only else []
        out["verification_scope"] = "static_ast_o3_only" if ast_only else "static_mir_smt"
        out["checks_executed"] = checks_executed
        out["checks_skipped"] = checks_skipped

        meta = static_report.metadata or {}
        verdict = (
            Verdict.PASS
            if static_report.status == "pass"
            else (Verdict.UNKNOWN if static_report.status == "unknown" else Verdict.FAIL)
        )
        rustc_err = ""
        if any(v.kind == "compile_error_in_hole" for v in static_report.violations):
            rustc_err = "\n".join(v.message for v in static_report.violations if v.kind == "compile_error_in_hole")
        diag = DiagnosticRouter.classify(
            EngineResult.from_payload(
                command="verify-refinement",
                payload={
                    "verdict": verdict.value,
                    "complete": static_report.status == "pass",
                    "facts": meta.get("facts"),
                    "domain": meta.get("domain") or [],
                    "simulation": meta.get("simulation"),
                    "protocol": meta.get("protocol"),
                    "init_status": meta.get("init_status"),
                    "reason": static_report.error,
                },
            ),
            rustc_output=rustc_err,
            current_solver=solver,
        )
        if not diag.offending_holes and static_report.offending_holes:
            diag.offending_holes = list(static_report.offending_holes)
        out["diagnosis"] = diag.as_dict()
        out["next_action"] = diag.next_action
        out["prompt_feedback"] = diag.to_prompt_feedback()
        return out

    solver_schema = {"type": "string", "enum": ["auto", "z3", "cvc5"]}
    return [
        ToolSpec(
            name="concplan_analyze_crate",
            description="Track A (Code-First): compile a trusted Rust crate offline, extract MIR synchronization/guards/InitStates, check optional protocol & domain_invariants, and return structured diagnosis + next_action.",
            input_schema={
                "type": "object",
                "properties": {
                    "crate_dir": {"type": "string"},
                    "contract": JSON_OR_PATH_SCHEMA,
                    "codegen_map": {"type": "string"},
                    "solver": solver_schema,
                    "require_init": {"type": "boolean", "default": False},
                    "include_locations": {
                        "type": "boolean",
                        "default": False,
                        "description": "Include raw per-statement MIR locations map (omitted by default to save LLM context tokens; always saved on disk at sync_ir_path).",
                    },
                },
                "required": ["crate_dir"],
                "additionalProperties": False,
            },
            handler=handle_analyze_crate,
        ),
        ToolSpec(
            name="concplan_verify_domain",
            description="Track A (Code-First): verify SyncIR critical-section and InitState domain_invariants via SMT and return counterexamples, diagnosis, and next_action.",
            input_schema={
                "type": "object",
                "properties": {
                    "sync_ir": JSON_OR_PATH_SCHEMA,
                    "contract": JSON_OR_PATH_SCHEMA,
                    "solver": solver_schema,
                    "require_init": {"type": "boolean", "default": False},
                },
                "required": ["sync_ir", "contract"],
                "additionalProperties": False,
            },
            handler=handle_verify_domain,
        ),
        ToolSpec(
            name="concplan_codegen_skeleton",
            description="Track B Stage 3: generate an Anchor Safe Rust skeleton crate (src/main.rs, src/domain.rs) with SeqHole/FnHole/TypeHole placeholders.",
            input_schema={
                "type": "object",
                "properties": {
                    "program": JSON_OR_PATH_SCHEMA,
                    "out_dir": {"type": "string", "description": "Optional destination directory for the generated Cargo project."},
                    "requirements": {"type": "string", "description": "Optional requirements text to include a formatted fill_prompt."},
                },
                "required": ["program"],
                "additionalProperties": False,
            },
            handler=handle_codegen_skeleton,
        ),
        ToolSpec(
            name="concplan_fill_holes",
            description="Track B Stage 3: fill SeqHole (h*), FnHole (fn_*), and TypeHole (th*) placeholders in an Anchor skeleton and emit codegen_filled.json with exact line ranges.",
            input_schema={
                "type": "object",
                "properties": {
                    "skeleton_dir": {"type": "string"},
                    "filled_dir": {"type": "string", "description": "Optional output crate directory."},
                    "fills": {"type": "object", "description": "Map of hole ID (h*, fn_*, or th*) to Safe Rust code."},
                    "type_fills": {"type": "object", "description": "Optional explicit map of TypeHole ID (th*) to pure Rust struct/impl code."},
                },
                "required": ["skeleton_dir", "fills"],
                "additionalProperties": False,
            },
            handler=handle_fill_holes,
        ),
        ToolSpec(
            name="concplan_verify_code",
            description="Track B Stage 4: verify a filled Anchor Rust crate using AstHolePurity (O1), O3DataGuard, and unified MIR stuttering refinement + domain_invariants SMT (O2+SMT) with structured diagnosis.",
            input_schema={
                "type": "object",
                "properties": {
                    "skeleton_dir": {"type": "string"},
                    "filled_dir": {"type": "string"},
                    "program": JSON_OR_PATH_SCHEMA,
                    "contract": JSON_OR_PATH_SCHEMA,
                    "codegen_map_path": {"type": "string"},
                    "ast_only": {"type": "boolean", "default": False},
                    "modular": {"type": "boolean", "default": False},
                    "focus_modules": {"type": "array", "items": {"type": "string"}},
                    "solver": solver_schema,
                    "require_init": {"type": "boolean", "default": False},
                },
                "required": ["skeleton_dir", "filled_dir"],
                "additionalProperties": False,
            },
            handler=handle_verify_code,
        ),
    ]
