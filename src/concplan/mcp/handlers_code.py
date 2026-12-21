"""MCP tool handlers for Stage 3 Rust skeleton codegen, hole filling, and Stage 4 verification."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ..core.concverify_client import ConcverifyClient
from ..code_verify.conformance import (
    codegen,
    collect_traces,
    conform_all,
    fill_prompt,
    fn_holes_of,
    holes_of,
    o3_obligations_of,
    type_holes_of,
)
from ..code_verify.holes import list_src_rs_files
from ..code_verify.static_verify import (
    AstHolePurityPlugin,
    CompositeStaticVerifier,
    LockbudPlugin,
    O3DataGuardPlugin,
    SpnMirRefinementPlugin,
    fill_holes_marked,
)
from .protocol import ToolSpec
from .workspace import JSON_OR_PATH_SCHEMA, McpWorkspace


def build_code_tool_specs(ws: McpWorkspace) -> list[ToolSpec]:
    """Build Stage 3-4 Rust skeleton codegen, hole-fill, and MIR verification MCP tools."""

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
        mode = str(args.get("mode") or "anchor")
        cg_map = codegen(prog_path, skel_dir, mode=mode, binary=binary)
        holes = holes_of(skel_dir)
        fn_holes = fn_holes_of(skel_dir)
        type_holes = type_holes_of(skel_dir)
        o3_obligations = o3_obligations_of(skel_dir)
        files = list_src_rs_files(skel_dir)
        out: dict[str, Any] = {
            "mode": cg_map.get("mode", mode),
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
                )
            )
        if bool(args.get("run_lockbud", False)):
            plugins.append(LockbudPlugin(lockbud_binary=ws.lockbud_binary, timeout=ws.timeout))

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

        if bool(args.get("run_dynamic_conform", False)) and static_report.status == "pass":
            if spec_path is None:
                raise ValueError("'program' is required when 'run_dynamic_conform' is true")
            cmap_data: dict[str, Any] = {}
            if cmap_path is not None and cmap_path.is_file():
                cmap_data = json.loads(cmap_path.read_text(encoding="utf-8"))
            elif (filled_dir / "codegen_filled.json").is_file():
                cmap_data = json.loads((filled_dir / "codegen_filled.json").read_text(encoding="utf-8"))
            if str(cmap_data.get("mode") or "") == "anchor":
                out["dynamic_report"] = {
                    "skipped": True,
                    "mode": "anchor",
                    "dynamic_conformance_status": "not_applicable_anchor",
                    "reason": "Anchor Safe Rust emits zero-instrumentation std::sync primitives without cir_trace",
                }
                checks_skipped.append("dynamic_conformance")
                out["verification_scope"] = "static_only_dynamic_skipped"
                out["dynamic_conformance_status"] = "not_applicable_anchor"
                out["status"] = "verified_static_only"
            else:
                native_runs = int(args.get("native_runs", 5))
                miri_seeds = int(args.get("miri_seeds", 0))
                if native_runs + miri_seeds <= 0:
                    out["dynamic_report"] = {
                        "verdict": "invalid_config",
                        "passed": False,
                        "bounded_finite_traces_only": True,
                        "reason": "run_dynamic_conform=True requires native_runs + miri_seeds >= 1",
                    }
                    out["status"] = "invalid_config"
                    out["ok"] = False
                    out["dynamic_conformance_status"] = "invalid_config"
                else:
                    traces = collect_traces(
                        filled_dir,
                        native_runs=native_runs,
                        miri_seeds=miri_seeds,
                        run_miri=miri_seeds > 0,
                        calls_dir=call_dir / "dynamic-traces",
                    )
                    dyn = conform_all(
                        spec_path,
                        traces,
                        binary=ws.resolve_concir_binary(),
                        planned_native_runs=native_runs,
                        planned_miri_seeds=miri_seeds,
                        requested=True,
                        required=True,
                    )
                    out["dynamic_report"] = dyn
                    checks_executed.append("dynamic_conformance")
                    dyn_verdict = str(dyn.get("verdict") or ("pass" if dyn.get("passed") else "fail"))
                    if not dyn.get("passed"):
                        out["status"] = "unknown" if dyn_verdict in ("insufficient_evidence", "incomplete") else "fail_refinement"
                        out["ok"] = False
                        out["dynamic_conformance_status"] = dyn_verdict
                    else:
                        out["dynamic_conformance_status"] = "pass"
                out["verification_scope"] = "static_and_dynamic"
        else:
            checks_skipped.append("dynamic_conformance")
            out["verification_scope"] = "static_ast_o3_only" if ast_only else "static_only"
            out["dynamic_conformance_status"] = "not_requested"

        out["checks_executed"] = checks_executed
        out["checks_skipped"] = checks_skipped
        return out

    def unified(args: dict[str, Any], *, domain: bool) -> dict[str, Any]:
        directory = ws.new_call_dir("concverify")
        client = ConcverifyClient(binary=ws.concir_binary, timeout=ws.timeout)
        solver = args.get("solver", "auto")
        contract = None
        if "contract" in args:
            contract = ws.materialize_json(args["contract"], directory, "contract.json", field_name="contract")
        if domain:
            if contract is None:
                raise ValueError("contract required")
            ir = ws.materialize_json(args["sync_ir"], directory, "sync.json", field_name="sync_ir")
            return client.verify_domain(ir, contract, directory, solver)
        mapping = Path(args["codegen_map"]) if args.get("codegen_map") else None
        return client.analyze_crate(Path(args["crate_dir"]), directory, contract, solver, mapping)

    solver_schema = {"type": "string", "enum": ["auto", "z3", "cvc5"]}
    return [
        ToolSpec(
            name="concplan_analyze_crate",
            description="Compile a trusted Rust crate offline and analyze MIR synchronization, guards and optional domain invariants. Cargo may execute build scripts.",
            input_schema={"type": "object", "properties": {
                "crate_dir": {"type": "string"}, "contract": JSON_OR_PATH_SCHEMA,
                "codegen_map": {"type": "string"}, "solver": solver_schema,
            }, "required": ["crate_dir"]},
            handler=lambda args: unified(args, domain=False),
        ),
        ToolSpec(
            name="concplan_verify_domain",
            description="Verify SyncIR critical-section invariants and report SMT counterexamples or incomplete checks.",
            input_schema={"type": "object", "properties": {
                "sync_ir": JSON_OR_PATH_SCHEMA, "contract": JSON_OR_PATH_SCHEMA,
                "solver": solver_schema,
            }, "required": ["sync_ir", "contract"]},
            handler=lambda args: unified(args, domain=True),
        ),
        ToolSpec(
            name="concplan_codegen_skeleton",
            description="Generate a MIR-clean multi-file Rust skeleton crate (src/main.rs, src/<mod>.rs, src/domain.rs) with SeqHole and TypeHole placeholders.",
            input_schema={
                "type": "object",
                "properties": {
                    "program": JSON_OR_PATH_SCHEMA,
                    "out_dir": {"type": "string", "description": "Optional destination directory for the generated Cargo project."},
                    "requirements": {"type": "string", "description": "Optional requirements text to include a formatted fill_prompt."},
                    "mode": {"type": "string", "enum": ["anchor", "mechanical"], "default": "anchor"},
                },
                "required": ["program"],
                "additionalProperties": False,
            },
            handler=handle_codegen_skeleton,
        ),
        ToolSpec(
            name="concplan_fill_holes",
            description="Fill SeqHole (h*) and TypeHole (th*) placeholders in a generated Rust skeleton and emit codegen_filled.json with exact line ranges.",
            input_schema={
                "type": "object",
                "properties": {
                    "skeleton_dir": {"type": "string"},
                    "filled_dir": {"type": "string", "description": "Optional output crate directory."},
                    "fills": {"type": "object", "description": "Map of hole ID (h* or th*) to pure Rust code."},
                    "type_fills": {"type": "object", "description": "Optional explicit map of TypeHole ID (th*) to pure Rust struct/impl code."},
                },
                "required": ["skeleton_dir", "fills"],
                "additionalProperties": False,
            },
            handler=handle_fill_holes,
        ),
        ToolSpec(
            name="concplan_verify_code",
            description="Verify a filled Rust crate using AstHolePurityPlugin (O1), SpnMirRefinementPlugin (O2 whole-program or modular), optional Lockbud, and optional dynamic trace conformance.",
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
                    "run_lockbud": {"type": "boolean", "default": False},
                    "run_dynamic_conform": {"type": "boolean", "default": False},
                    "native_runs": {"type": "integer", "default": 5},
                    "miri_seeds": {"type": "integer", "default": 0},
                },
                "required": ["skeleton_dir", "filled_dir"],
                "additionalProperties": False,
            },
            handler=handle_verify_code,
        ),
    ]
