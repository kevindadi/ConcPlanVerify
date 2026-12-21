"""CLI argument parser definitions for ``concplan`` (v9 Dual-Track FSM Workflow)."""

from __future__ import annotations

import argparse
from pathlib import Path

from ..core.toolchain import CONCVERIFY_RELEASE, find_concverify, resolve_exe_in_dir


def default_binary() -> str:
    found = find_concverify()
    if found is not None:
        return str(found)
    return str(resolve_exe_in_dir(CONCVERIFY_RELEASE, "concverify"))


def add_provider_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--provider",
        default="deepseek",
        choices=["deepseek", "qwen", "scripted"],
        help="LLM provider backend (default: deepseek)",
    )
    parser.add_argument("--script", help="Fallback JSON list of scripted responses (for --provider scripted)")
    parser.add_argument("--model", help="LLM model id (for deepseek/qwen)")
    parser.add_argument("--api-key-env", help="Env var holding the LLM API key")
    parser.add_argument("--base-url", help="Override OpenAI-compatible endpoint base URL")
    parser.add_argument("--llm-timeout", type=float, default=120.0)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="concplan",
        description="ConcPlanVerify v9 CLI: Dual-Track FSM Verification (Code-First & Plan-First) over unified concverify",
    )
    parser.add_argument(
        "--binary",
        default=default_binary(),
        help="Path to concverify binary (or set CONCVERIFY_BIN)",
    )
    parser.add_argument(
        "--out",
        default=str(Path.cwd() / "concplan-out"),
        help="Directory for per-call inputs, outputs, and workflow artifacts",
    )
    parser.add_argument("--timeout", type=float, default=60.0)
    sub = parser.add_subparsers(dest="command", required=True)

    # ---- Track A: Code-First analyze & resume ----
    p = sub.add_parser(
        "analyze",
        help="Track A (Code-First): analyze a Rust crate with MIR + optional protocol/domain contract and triage",
    )
    p.add_argument("crate_dir", help="Path to the Rust crate directory to analyze")
    p.add_argument("--contract", help="Optional contract JSON path (protocol properties and/or domain_invariants)")
    p.add_argument("--codegen-map", help="Optional Anchor codegen_filled.json mapping")
    p.add_argument("--require-init", action="store_true", help="Require matching InitState base-case proofs")
    p.add_argument("--solver", default="auto", choices=["auto", "z3", "cvc5"])
    p.add_argument("--max-rounds", type=int, default=4)
    p.add_argument("--report", help="Write CodeFirstResult JSON here")

    p = sub.add_parser(
        "resume",
        help="Resume a paused or interrupted Track A / Track B FSM workflow from run_dir/state.json",
    )
    p.add_argument("run_dir", help="Workflow run directory containing state.json")
    p.add_argument("--approve", action="store_true", help="Approve waiting Track B plan before building")
    p.add_argument(
        "--require-init",
        action="store_true",
        default=None,
        help="Override saved config to require matching InitState base-case proofs",
    )
    p.add_argument(
        "--solver",
        default=None,
        choices=["auto", "z3", "cvc5"],
        help="Override saved SMT solver selection",
    )
    p.add_argument(
        "--provider",
        default=None,
        choices=["deepseek", "qwen", "scripted"],
        help="Optional LLM provider when resuming stages that need code/hole synthesis",
    )
    p.add_argument("--script", help="Fallback JSON list of scripted responses (for --provider scripted)")
    p.add_argument("--hole-script", help="Scripted JSON responses for Track B hole filling on resume")
    p.add_argument("--patch-script", help="Scripted JSON responses for Track A iterative patching on resume")
    p.add_argument("--model", help="LLM model id (for deepseek/qwen)")
    p.add_argument("--api-key-env", help="Env var holding the LLM API key")
    p.add_argument("--base-url", help="Override OpenAI-compatible endpoint base URL")
    p.add_argument("--llm-timeout", type=float, default=120.0)
    p.add_argument("--report", help="Write resumed workflow JSON here")

    # ---- Track B: Plan -> Revise -> Build orchestration commands ----
    p = sub.add_parser(
        "plan",
        help="Track B: run NL-Only Verified Plan Mode (NL -> IntentContract -> SCIR+UniPN -> plan.md) or revise a plan",
    )
    p.add_argument("--nl-spec", help="raw natural-language specification text")
    p.add_argument("--nl-file", help="path to raw natural-language specification file")
    p.add_argument("--example", help="example id under examples/ (loads spec.md)")
    p.add_argument("--examples-dir", help="override examples directory")
    p.add_argument("--from", dest="from_plan", help="existing plan directory or plan_bundle.json to revise")
    p.add_argument("--revise", help="natural-language revision feedback (requires --from)")
    p.add_argument("--approve", action="store_true", help="mark the generated/revised plan as approved")
    p.add_argument("--interactive", action="store_true", help="review/revise plan interactively via stdin before exiting")
    add_provider_args(p)
    p.add_argument("--intent-script", help="scripted JSON responses for plan_intent_contract")
    p.add_argument("--scir-script", help="scripted JSON responses for plan_scir_design")
    p.add_argument("--repair-script", help="scripted JSON responses for plan_scir_repair")
    p.add_argument("--blueprint-script", help="scripted JSON responses for plan_blueprint_md")
    p.add_argument("--max-intent-rounds", type=int, default=3)
    p.add_argument("--max-scir-rounds", type=int, default=4)
    p.add_argument("--no-por", action="store_true", help="disable Partial-Order Reduction during exploration")
    p.add_argument("--no-deterministic-repair", action="store_true", help="disable deterministic lock-order repair")
    p.add_argument("--report", help="write PlanBundle JSON summary here")

    p = sub.add_parser("revise", help="revise an existing PlanBundle using natural-language feedback")
    p.add_argument("--from", dest="from_plan", required=True, help="existing plan directory or plan_bundle.json")
    p.add_argument("--feedback", required=True, help="natural-language revision instructions")
    p.add_argument("--approve", action="store_true", help="approve the revised plan immediately")
    add_provider_args(p)
    p.add_argument("--intent-script", help="scripted JSON responses for plan_intent_contract")
    p.add_argument("--scir-script", help="scripted JSON responses for plan_scir_design")
    p.add_argument("--repair-script", help="scripted JSON responses for plan_scir_repair")
    p.add_argument("--blueprint-script", help="scripted JSON responses for plan_blueprint_md")
    p.add_argument("--max-intent-rounds", type=int, default=3)
    p.add_argument("--max-scir-rounds", type=int, default=4)
    p.add_argument("--no-por", action="store_true", help="disable Partial-Order Reduction during exploration")
    p.add_argument("--report", help="write revised PlanBundle JSON summary here")

    p = sub.add_parser("build", help="compile and verify Anchor Safe Rust from an approved PlanBundle (Stage 3-4)")
    p.add_argument("--plan", required=True, help="path to plan directory or plan_bundle.json")
    p.add_argument("--approve", action="store_true", help="mark unapproved plan as approved before building")
    add_provider_args(p)
    p.add_argument("--hole-script", help="scripted JSON responses for SeqHole/TypeHole filling and repair")
    p.add_argument("--monolithic-fill", action="store_true", help="fill all holes in one monolithic prompt instead of per-subtask stepwise refinement")
    p.add_argument("--max-hole-rounds", type=int, default=3)
    p.add_argument("--max-escalations", type=int, default=1)
    p.add_argument("--auto-escalate-replan", action="store_true", help="automatically revise & re-approve plan on Loop C escalation")
    p.add_argument("--modular-refinement", action="store_true", help="enable per-module MIR refinement")
    p.add_argument("--focus-module", action="append", help="explicit module(s) for modular refinement")
    p.add_argument("--ast-only", action="store_true", help="run only AstHolePurityPlugin + O3DataGuardPlugin (skip MIR)")
    p.add_argument("--spn-binary", help="explicit path to concverify-mir binary")
    p.add_argument("--solver", default="auto", choices=["auto", "z3", "cvc5"])
    p.add_argument("--require-init", action="store_true", help="require InitState base-case proof for single-state domain invariants")
    p.add_argument("--report", help="write E2EResult JSON here")

    p = sub.add_parser("e2e", help="run one-shot NL-only Plan -> Approve -> Build verification pipeline")
    p.add_argument("--nl-spec", help="raw natural-language specification text")
    p.add_argument("--nl-file", help="path to raw natural-language specification file")
    p.add_argument("--example", help="example id under examples/ (loads spec.md)")
    p.add_argument("--examples-dir", help="override examples directory")
    p.add_argument("--contract", help="optional low-level frozen contract JSON path (bypass Plan Mode)")
    add_provider_args(p)
    p.add_argument("--intent-script", help="scripted JSON responses for plan_intent_contract")
    p.add_argument("--scir-script", help="scripted JSON responses for plan_scir_design")
    p.add_argument("--repair-script", help="scripted JSON responses for plan_scir_repair")
    p.add_argument("--blueprint-script", help="scripted JSON responses for plan_blueprint_md")
    p.add_argument("--hole-script", help="optional scripted JSON responses for hole filling/repair")
    p.add_argument("--initial-program", help="optional initial CIR/SCIR JSON path (with --contract)")
    p.add_argument("--max-cir-rounds", type=int, default=4)
    p.add_argument("--max-hole-rounds", type=int, default=3)
    p.add_argument("--max-escalations", type=int, default=2)
    p.add_argument("--engine", default="petri", choices=["petri", "interp"])
    p.add_argument("--monolithic-fill", action="store_true", help="fill all holes in one monolithic prompt instead of per-subtask stepwise refinement")
    p.add_argument("--no-por", action="store_true", help="disable Partial-Order Reduction during exploration")
    p.add_argument("--modular-refinement", action="store_true", help="enable per-module MIR refinement")
    p.add_argument("--focus-module", action="append", help="explicit module(s) for modular refinement")
    p.add_argument("--ast-only", action="store_true", help="run only AstHolePurityPlugin + O3DataGuardPlugin (skip MIR)")
    p.add_argument("--spn-binary", help="explicit path to concverify-mir binary")
    p.add_argument("--solver", default="auto", choices=["auto", "z3", "cvc5"])
    p.add_argument("--require-init", action="store_true")
    p.add_argument("--report", help="write E2EResult JSON here")

    # ---- Backend pass-through & utility commands ----
    p = sub.add_parser("check", help="validate CIR/SCIR program")
    p.add_argument("program")

    p = sub.add_parser("support", help="check verification supportability")
    p.add_argument("program")

    p = sub.add_parser("explore", help="explore CIR program against contract")
    p.add_argument("program")
    p.add_argument("contract")
    p.add_argument("--engine", default="petri", choices=["petri", "interp"])
    p.add_argument("--no-por", action="store_true", help="disable Ample-set Partial-Order Reduction")

    p = sub.add_parser("lower", help="lower SCIR structured_body to flat CIR + TraceMap")
    p.add_argument("program")
    p.add_argument("--output", help="write lowered CIR JSON here")
    p.add_argument("--trace-map", help="write concir-trace-map/1 JSON here")

    p = sub.add_parser("summarize", help="compute modular sync summaries and lock-cycle check")
    p.add_argument("program")
    p.add_argument("--module", help="optional single module name to summarize")
    p.add_argument("--output", help="write concir-module-summary/1 JSON here")

    p = sub.add_parser("verify-refinement", help="verify code-to-model stuttering refinement and domain_invariants")
    p.add_argument("--spec", required=True, help="verified CIR program JSON")
    p.add_argument("--impl-net", "--impl", dest="impl_net", required=True, help="extracted SyncIR JSON")
    p.add_argument("--contract", help="optional contract JSON (protocol + domain_invariants)")
    p.add_argument("--codegen-map", help="optional codegen.json / codegen_filled.json")
    p.add_argument("--module", help="optional single module name for modular refinement")
    p.add_argument("--project-dir", help="optional filled Rust crate directory")
    p.add_argument("--solver", default="auto", choices=["auto", "z3", "cvc5"])
    p.add_argument("--require-init", action="store_true")
    p.add_argument("--output", help="write refinement report JSON here")

    p = sub.add_parser("validate-contract", help="validate contract schema (properties + domain_invariants), grounding, and vacuity (Rust SSoT)")
    p.add_argument("contract", help="contract JSON path")
    p.add_argument("--requirements", help="optional validation context JSON path")
    p.add_argument("--no-strict-entities", action="store_true")
    p.add_argument("--no-require-non-vacuous", action="store_true")
    p.add_argument("--normalize", action="store_true")
    p.add_argument("--output", help="write concir-contract-validation/1 JSON here")

    p = sub.add_parser("explain-contract", help="render deterministic NL explanation of a contract JSON")
    p.add_argument("contract", help="contract JSON path")
    p.add_argument("--output", help="write concir-contract-explanation/1 JSON here")

    p = sub.add_parser("repair", help="run deterministic backend repair search")
    p.add_argument("program")
    p.add_argument("contract")
    p.add_argument("--strategy", default="c", choices=["a", "b", "c"])
    p.add_argument("--candidate-budget", type=int, default=64)
    p.add_argument("--verification-budget", type=int, default=64)
    p.add_argument("--max-depth", type=int, default=4)
    p.add_argument("--max-total-edits", type=int, default=4)

    p = sub.add_parser("list-examples", help="print JSON summary of NL-only examples")
    p.add_argument("--examples-dir", help="override examples directory")

    p = sub.add_parser("mcp", help="run the ConcPlanVerify MCP stdio server (or inspect tools)")
    p.add_argument("--workdir", help="override workspace directory for MCP tool artifacts")
    p.add_argument("--spn-binary", help="explicit path to concverify-mir binary (overrides CONCVERIFY_MIR)")
    p.add_argument("--list-tools", action="store_true", help="print registered MCP tools/resources/prompts and exit")

    return parser
