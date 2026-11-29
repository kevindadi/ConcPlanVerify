"""Prompt assets and structured verification feedback builders.

Active prompt assets are bundled in the ``concplan.prompts`` package and
loaded via ``importlib.resources.files("concplan.prompts")``:
- ``plan_intent_contract.md`` — NL -> Goals (G1..Gn), Explicit Assumptions (A1..Ak), Scope & Contract
- ``scir_generation.md``      — SCIR v4.0 concurrency model generation prompt
- ``plan_scir_repair.md``     — LLM causal counterexample diagnosis & SCIR repair prompt
- ``plan_blueprint_md.md``    — Verified Plan visual Markdown + Mermaid blueprint synthesis
- ``anchor_rust_synthesis.md``— Default Anchor Safe Rust synthesis prompt
- ``hole_repair.md``          — Sequential hole-filling, Loop B repair, and Loop C escalation
"""

from __future__ import annotations

from importlib import resources
import json
from typing import Any

from .json_utils import sha256_bytes

PLAN_INTENT_CONTRACT_ASSET = "plan_intent_contract.md"
SCIR_GENERATION_ASSET = "scir_generation.md"
PLAN_SCIR_REPAIR_ASSET = "plan_scir_repair.md"
PLAN_BLUEPRINT_MD_ASSET = "plan_blueprint_md.md"
ANCHOR_SYNTHESIS_ASSET = "anchor_rust_synthesis.md"
HOLE_REPAIR_ASSET = "hole_repair.md"

PLAN_PROMPT_ASSETS = (
    PLAN_INTENT_CONTRACT_ASSET,
    SCIR_GENERATION_ASSET,
    PLAN_SCIR_REPAIR_ASSET,
    PLAN_BLUEPRINT_MD_ASSET,
)

BUILD_PROMPT_ASSETS = (
    ANCHOR_SYNTHESIS_ASSET,
    HOLE_REPAIR_ASSET,
)

ACTIVE_PROMPT_ASSETS = PLAN_PROMPT_ASSETS + BUILD_PROMPT_ASSETS
ALL_PROMPT_ASSETS = ACTIVE_PROMPT_ASSETS


def _prompt_files():
    return resources.files("concplan.prompts")


def _read(name: str) -> str:
    return _prompt_files().joinpath(name).read_text(encoding="utf-8")


def prompt_asset_record(*, include_stage0: bool = False) -> dict[str, str]:
    """Return ``{filename: sha256}`` for bundled prompt assets."""
    del include_stage0
    files = _prompt_files()
    out: dict[str, str] = {}
    for name in ACTIVE_PROMPT_ASSETS:
        data = files.joinpath(name).read_bytes()
        out[name] = sha256_bytes(data)
    return out


def plan_intent_contract_system_prompt() -> str:
    """Plan Step 1 prompt: NL -> goals, explicit assumptions, scope, entities, and Contract."""
    return _read(PLAN_INTENT_CONTRACT_ASSET)


def scir_generation_system_prompt() -> str:
    """Plan Step 2 prompt: Intent & Contract -> SCIR concurrency model."""
    return _read(SCIR_GENERATION_ASSET)


def plan_scir_repair_system_prompt() -> str:
    """Plan Step 2 repair prompt: LLM causal counterexample diagnosis & SCIR repair."""
    return _read(PLAN_SCIR_REPAIR_ASSET)


def plan_blueprint_md_system_prompt() -> str:
    """Plan Step 3 prompt: verified Intent + SCIR + Proof -> visual Markdown/Mermaid plan.md."""
    return _read(PLAN_BLUEPRINT_MD_ASSET)


def hole_repair_system_prompt() -> str:
    """Hole-filling (SeqHole + TypeHole), Loop B hole-local repair, and Loop C escalation prompt."""
    return _read(HOLE_REPAIR_ASSET)


def anchor_synthesis_system_prompt() -> str:
    """Default Anchor Safe Rust synthesis prompt for `@fn_begin` functions and `Guarded_*` data guards."""
    return _read(ANCHOR_SYNTHESIS_ASSET)


# Clean aliases for convenience
generation_system_prompt = scir_generation_system_prompt
local_revision_system_prompt = plan_scir_repair_system_prompt


def generation_user_prompt(requirements: str, contract: dict[str, Any]) -> str:
    return (
        "Produce one ConcIR / SCIR program for the requirements below. The contract is "
        "frozen and supplied by the caller; do not modify it.\n\n"
        "<domain_requirements>\n"
        f"{requirements.strip()}\n"
        "</domain_requirements>\n\n"
        "<contract>\n"
        f"{json.dumps(contract, ensure_ascii=False, indent=2)}\n"
        "</contract>\n\n"
        "Output only the JSON object."
    )


def retry_user_prompt(
    requirements: str,
    contract: dict[str, Any],
    *,
    previous_candidate: str,
    feedback: dict[str, Any],
) -> str:
    return (
        "Revise the ConcIR / SCIR candidate for the same requirements. The requirements "
        "and the frozen contract are authoritative; the feedback is repair "
        "context.\n\n"
        "<domain_requirements>\n"
        f"{requirements.strip()}\n"
        "</domain_requirements>\n\n"
        "<contract>\n"
        f"{json.dumps(contract, ensure_ascii=False, indent=2)}\n"
        "</contract>\n\n"
        "<previous_candidate>\n"
        f"{previous_candidate}\n"
        "</previous_candidate>\n\n"
        "<verification_feedback>\n"
        f"{json.dumps(feedback, ensure_ascii=False, indent=2)}\n"
        "</verification_feedback>\n\n"
        "Output only the revised JSON object."
    )


def llm_user_prompt_builder(request) -> str:
    """Adapter used by :class:`~concplan.core.providers.LlmCandidateProvider`."""
    if request.feedback is None:
        return generation_user_prompt(request.requirements, request.contract)
    return retry_user_prompt(
        request.requirements,
        request.contract,
        previous_candidate=request.previous_candidate or "",
        feedback={"rendered": request.feedback},
    )


def hole_user_prompt_builder(request) -> str:
    """Adapter for hole filling / repair where ``request.requirements`` already carries the hole prompt."""
    return request.requirements


def build_check_feedback(result) -> dict[str, Any]:
    payload = result.payload or {}
    diagnostics = payload.get("diagnostics", []) or []
    return {
        "stage": "check",
        "status": result.status,
        "valid": payload.get("valid"),
        "validation_diagnostics": diagnostics,
        "process_error": result.error if result.kind != "semantic" else None,
    }


def build_explore_feedback(
    result, *, preserved_ids: list[str] | None = None
) -> dict[str, Any]:
    del preserved_ids
    payload = result.payload or {}
    properties = payload.get("properties", []) or []
    failed_properties = []
    vacuous_properties = []
    for p in properties:
        if not isinstance(p, dict):
            continue
        is_vacuous = bool(p.get("vacuous")) or bool(p.get("vacuous_antecedents"))
        if is_vacuous:
            vacuous_properties.append({
                "id": p.get("id"),
                "outcome": p.get("outcome"),
                "vacuous": True,
                "vacuous_antecedents": list(p.get("vacuous_antecedents") or []),
                "explanation": p.get("explanation"),
            })
        if p.get("outcome") not in (None, "PASS"):
            entry: dict[str, Any] = {
                "id": p.get("id"),
                "outcome": p.get("outcome"),
                "detail": p.get("detail"),
            }
            if is_vacuous:
                entry["vacuous"] = True
                entry["vacuous_antecedents"] = list(p.get("vacuous_antecedents") or [])
            if p.get("explanation"):
                entry["explanation"] = p.get("explanation")
            failed_properties.append(entry)
    preserved_unmet = [
        p
        for p in failed_properties
        if (p.get("id") or "").startswith("preserved:")
    ]
    diagnostics = []
    for d in payload.get("diagnostics", []) or []:
        diagnostics.append({
            "property": d.get("property"),
            "outcome": d.get("outcome"),
            "triage_category": d.get("triage_category"),
            "message": d.get("message"),
            "complete": d.get("complete"),
            "counterexample_names": d.get("counterexample_names"),
            "counterexample": d.get("counterexample"),
            "causal_trace": d.get("causal_trace"),
            "cir_statements": _named_cir_statements(d.get("cir_statements")),
            "blocked": _named_blocked(d.get("blocked")),
            "doom_state": d.get("doom_state"),
            "proven_facts": d.get("proven_facts"),
            "boundary_events": payload.get("boundary_events"),
            "repair_hints": d.get("repair_hints"),
        })
    note = (
        "UNKNOWN means the analysis did not complete; it is not a proof of "
        "safety. FAIL with complete=false may already contain a counterexample."
    )
    if vacuous_properties:
        note += (
            " VACUOUS FAIL: One or more CTL/LTL implication properties failed non-vacuity "
            "because their antecedent was never reachable in any state; revise the model so "
            "the antecedent condition is genuinely reachable."
        )
    return {
        "stage": "explore",
        "outcome": result.outcome,
        "complete": result.complete,
        "failed_properties": failed_properties,
        "vacuous_properties": vacuous_properties,
        "preserved_unmet": preserved_unmet,
        "diagnostics": diagnostics,
        "unsupported": payload.get("unsupported"),
        "invalid": payload.get("invalid"),
        "note": note,
    }


def _named_cir_statements(statements: Any) -> list[dict[str, Any]]:
    """Keep the backend's named statements; a missing sid is unknown, not None."""
    out: list[dict[str, Any]] = []
    if isinstance(statements, list):
        for stmt in statements:
            if not isinstance(stmt, dict):
                continue
            sid = stmt.get("sid")
            out.append({
                "module": stmt.get("module"),
                "function": stmt.get("function"),
                "sid": sid if sid not in (None, "") else "<unknown>",
            })
    return out


def _named_blocked(blocked: Any) -> list[dict[str, Any]]:
    """Keep the backend's blocked entries with their resolved resource names."""
    out: list[dict[str, Any]] = []
    if isinstance(blocked, list):
        for b in blocked:
            if not isinstance(b, dict):
                continue
            out.append({
                "thread": b.get("thread"),
                "kind": b.get("kind"),
                "resource": b.get("resource_name") or b.get("resource"),
                "detail": b.get("detail"),
                "waiting_on": b.get("waiting"),
            })
    return out


def render_feedback(feedback: dict[str, Any]) -> str:
    return json.dumps(feedback, ensure_ascii=False, indent=2)
