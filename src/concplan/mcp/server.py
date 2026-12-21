"""ConcPlanVerify v9 MCP server assembly (tools, resources, and workflow prompts)."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

from .. import __version__
from ..core.env import load_dotenv
from ..core.prompts import (
    anchor_synthesis_system_prompt,
    hole_repair_system_prompt,
    plan_blueprint_md_system_prompt,
    plan_intent_contract_system_prompt,
    plan_scir_repair_system_prompt,
    scir_generation_system_prompt,
)
from ..core.toolchain import REPO
from .handlers_code import build_code_tool_specs
from .handlers_model import build_model_tool_specs
from .protocol import McpServer, PromptArgument, PromptSpec, ResourceSpec
from .workspace import McpWorkspace


def register_concplan_tools(server: McpServer, ws: McpWorkspace) -> None:
    """Register all ConcPlanVerify v9 MCP tools on ``server``."""
    for spec in [*build_model_tool_specs(ws), *build_code_tool_specs(ws)]:
        server.register_tool(spec)

SERVER_INSTRUCTIONS = """ConcPlanVerify v9 MCP server for Dual-Track Formally Verified Concurrent Rust.

Track A (Code-First — existing or agent-authored Rust crates, zero extra LLM API key):
1. Check binaries via `concplan_toolchain_status`.
2. Run `concplan_analyze_crate` with `crate_dir` + optional protocol/domain `contract` (and `require_init=true` when constructors are in-crate).
3. Inspect the returned `diagnosis` + `next_action` (or run `concplan_diagnose_report`), apply targeted Safe Rust fixes, and re-verify until `verdict == "PASS"` and `complete == true`.

Track B (Plan-First — greenfield concurrency protocols):
1. Validate contracts (protocol properties + optional `domain_invariants`) via `concplan_validate_contract`.
2. Lower (`concplan_lower_scir`), check (`concplan_check_model`), explore (`concplan_explore_model`), and run deterministic repair (`concplan_repair_model`) on lock-order deadlocks.
3. After user approval of `plan.md`, run `concplan_codegen_skeleton` -> `concplan_fill_holes` -> `concplan_verify_code` (unified O1 + O2 stuttering refinement + O3 + domain_invariants SMT).
"""


def _read_repo_doc(rel_path: str) -> str:
    path = REPO / rel_path
    if not path.is_file():
        raise FileNotFoundError(f"repository documentation file not found: {path}")
    return path.read_text(encoding="utf-8")


def _register_resources(server: McpServer) -> None:
    resources = [
        ResourceSpec(
            uri="concplan://docs/readme",
            name="README.md",
            description="ConcPlanVerify overview, v8 Plan Mode workflow, repository layout, and CLI/MCP quickstart.",
            mime_type="text/markdown",
            reader=lambda: _read_repo_doc("README.md"),
        ),
        ResourceSpec(
            uri="concplan://docs/architecture",
            name="ARCHITECTURE.md",
            description="ConcPlanVerify architecture across UniPN, ConcIR, SPN, and Python Verified Plan Mode.",
            mime_type="text/markdown",
            reader=lambda: _read_repo_doc("docs/ARCHITECTURE.md"),
        ),
        ResourceSpec(
            uri="concplan://docs/refinement-spec",
            name="REFINEMENT_SPEC.md",
            description="Authoritative JSON wire schemas, CLI flags, and exit codes across backends and Python.",
            mime_type="text/markdown",
            reader=lambda: _read_repo_doc("docs/REFINEMENT_SPEC.md"),
        ),
        ResourceSpec(
            uri="concplan://prompts/plan-intent-contract",
            name="plan_intent_contract.md",
            description="Plan Step 1 prompt: NL -> Goals, Explicit Assumptions (A1..Ak), Scope, Entities & CTL/LTL Contract.",
            mime_type="text/markdown",
            reader=plan_intent_contract_system_prompt,
        ),
        ResourceSpec(
            uri="concplan://prompts/scir-generation",
            name="scir_generation.md",
            description="Plan Step 2 prompt: SCIR authoring guide grounded in IntentContract.",
            mime_type="text/markdown",
            reader=scir_generation_system_prompt,
        ),
        ResourceSpec(
            uri="concplan://prompts/plan-scir-repair",
            name="plan_scir_repair.md",
            description="Plan Step 2 repair prompt: targeted UniPN/ConcIR witness-guided SCIR repair.",
            mime_type="text/markdown",
            reader=plan_scir_repair_system_prompt,
        ),
        ResourceSpec(
            uri="concplan://prompts/plan-blueprint-md",
            name="plan_blueprint_md.md",
            description="Plan Step 3 prompt: synthesize visual GitHub-Flavored Markdown + Mermaid plan.md.",
            mime_type="text/markdown",
            reader=plan_blueprint_md_system_prompt,
        ),
        ResourceSpec(
            uri="concplan://prompts/anchor-rust-synthesis",
            name="anchor_rust_synthesis.md",
            description="Stage 3 prompt for filling Safe Rust SeqHole and TypeHole slots.",
            mime_type="text/markdown",
            reader=anchor_synthesis_system_prompt,
        ),
        ResourceSpec(
            uri="concplan://prompts/hole-repair",
            name="hole_repair.md",
            description="Loop B hole repair and Loop C escalation protocol.",
            mime_type="text/markdown",
            reader=hole_repair_system_prompt,
        ),
    ]
    for spec in resources:
        server.register_resource(spec)


def _register_prompts(server: McpServer) -> None:
    def render_plan(args: dict[str, str]) -> list[dict[str, object]]:
        spec = args.get("nl_spec", "")
        text = (
            "Run Verified Plan Mode for the natural-language concurrency request below:\n"
            "1. Use `concplan_plan` to extract explicit engineering defaults (`assumptions`), scope, formal CTL/LTL contract, and a UniPN-verified SCIR model rendered into `plan.md`.\n"
            "2. Present `plan.md` (goals, explicit assumptions, scope boundary, Mermaid diagrams, and proof summary) to the user for review.\n"
            "3. Only run `concplan_build_plan` after the user approves or iterates with `concplan_revise_plan`.\n\n"
            f"Specification:\n{spec}"
        )
        return [{"role": "user", "content": {"type": "text", "text": text}}]

    def render_revise(args: dict[str, str]) -> list[dict[str, object]]:
        plan_dir = args.get("plan_dir", "")
        feedback = args.get("feedback", "")
        text = (
            "Apply the user's natural-language feedback to the Verified Plan using `concplan_revise_plan`, "
            "re-verify the updated SCIR model via UniPN, and return the updated `plan.md` for approval.\n\n"
            f"Plan directory: {plan_dir}\nFeedback: {feedback}"
        )
        return [{"role": "user", "content": {"type": "text", "text": text}}]

    def render_repair(args: dict[str, str]) -> list[dict[str, object]]:
        violations = args.get("violations", "")
        holes = args.get("offending_holes", "")
        text = (
            "Repair ONLY the offending hole(s) below using pure Safe Rust (`O1` purity: no locks, atomics, channels, threads, unsafe, or unbounded loops). "
            "Apply your fix with `concplan_fill_holes` and re-check with `concplan_verify_code`. "
            "If synchronization changes are required, escalate back to Plan Mode (`concplan_revise_plan`) instead.\n\n"
            f"Offending holes: {holes}\nViolations:\n{violations}"
        )
        return [{"role": "user", "content": {"type": "text", "text": text}}]

    prompts = [
        PromptSpec(
            name="plan_concurrent_rust",
            description="NL-only Plan -> Review -> Build workflow for formally verified concurrent Rust.",
            arguments=[
                PromptArgument(
                    name="nl_spec",
                    description="Free-form natural-language specification.",
                    required=True,
                )
            ],
            renderer=render_plan,
        ),
        PromptSpec(
            name="revise_plan_with_feedback",
            description="Iterate on an existing Verified PlanBundle from natural-language user feedback.",
            arguments=[
                PromptArgument(name="plan_dir", description="Existing plan directory or plan_bundle.json path.", required=True),
                PromptArgument(name="feedback", description="User revision instructions in natural language.", required=True),
            ],
            renderer=render_revise,
        ),
        PromptSpec(
            name="repair_hole_violations",
            description="Loop B / Loop C workflow for repairing offending SeqHole or TypeHole violations.",
            arguments=[
                PromptArgument(
                    name="offending_holes",
                    description="Comma-separated list or JSON array of offending hole IDs.",
                    required=True,
                ),
                PromptArgument(
                    name="violations",
                    description="JSON diagnostics from `concplan_verify_code`.",
                    required=True,
                ),
            ],
            renderer=render_repair,
        ),
    ]
    for spec in prompts:
        server.register_prompt(spec)


def create_server(
    *,
    workdir: Path | str | None = None,
    concir_binary: Path | str | None = None,
    spn_binary: Path | str | None = None,
    timeout: float = 120.0,
) -> McpServer:
    """Create and configure the ConcPlanVerify MCP server with all tools, resources, and prompts."""
    resolved_workdir = (
        Path(workdir).expanduser().resolve()
        if workdir is not None
        else Path(tempfile.gettempdir()) / "concplan-mcp-workdir"
    )
    ws = McpWorkspace(
        workdir=resolved_workdir,
        concir_binary=concir_binary,
        spn_binary=spn_binary,
        timeout=timeout,
    )
    server = McpServer(
        name="concplan-mcp",
        version=__version__,
        instructions=SERVER_INSTRUCTIONS,
    )
    register_concplan_tools(server, ws)
    _register_resources(server)
    _register_prompts(server)
    return server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="concplan-mcp",
        description="ConcPlanVerify v9 Model Context Protocol (MCP) stdio server",
    )
    parser.add_argument(
        "--workdir",
        default=None,
        help="Workspace directory for intermediate verification/codegen artifacts",
    )
    parser.add_argument(
        "--binary",
        default=None,
        help="Path to concverify binary (overrides CONCVERIFY_BIN / CONCIR_BACKEND)",
    )
    parser.add_argument(
        "--spn-binary",
        default=None,
        help="Path to concverify-mir binary (overrides CONCVERIFY_MIR / CONCIR_SPN)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Subprocess timeout in seconds for backend tools (default: 120)",
    )
    parser.add_argument(
        "--list-tools",
        action="store_true",
        help="Print registered MCP tools, resources, and prompts as JSON and exit",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    load_dotenv(REPO / ".env")

    server = create_server(
        workdir=Path(args.workdir) if args.workdir else None,
        concir_binary=args.binary,
        spn_binary=args.spn_binary,
        timeout=args.timeout,
    )

    if args.list_tools:
        print(json.dumps(server.describe(), ensure_ascii=False, indent=2))
        return 0

    try:
        server.serve_stdio()
    except KeyboardInterrupt:
        print("concplan-mcp stopped", file=sys.stderr)
    return 0
