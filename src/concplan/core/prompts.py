"""Prompt assets and structured verification feedback builders.

Active prompt assets are bundled in the ``concplan.prompts`` package and
loaded via ``importlib.resources.files("concplan.prompts")``:
- ``scir_generation.md``      — SCIR v6.0 / CIR generation prompt
- ``hole_repair.md``          — sequential hole-filling, Loop B repair, and Loop C escalation
- ``cir_local_revision.md``   — function-scoped local CIR/SCIR revision prompt
- ``clauses_to_req_ir.md``    — Stage 0.4 clauses + contract -> Requirement Net IR (concir-req-ir/1)
"""

from __future__ import annotations

from importlib import resources
import json
from typing import Any

from .json_utils import sha256_bytes

SCIR_GENERATION_ASSET = "scir_generation.md"
HOLE_REPAIR_ASSET = "hole_repair.md"
ANCHOR_SYNTHESIS_ASSET = "anchor_rust_synthesis.md"
LOCAL_REVISION_ASSET = "cir_local_revision.md"
NL_TO_CLAUSES_ASSET = "nl_to_clauses.md"
CLAUSES_TO_CONTRACT_ASSET = "clauses_to_contract.md"
CLAUSES_TO_REQ_IR_ASSET = "clauses_to_req_ir.md"

ACTIVE_PROMPT_ASSETS = (
    SCIR_GENERATION_ASSET,
    HOLE_REPAIR_ASSET,
    ANCHOR_SYNTHESIS_ASSET,
    LOCAL_REVISION_ASSET,
)

STAGE0_PROMPT_ASSETS = (
    NL_TO_CLAUSES_ASSET,
    CLAUSES_TO_CONTRACT_ASSET,
    CLAUSES_TO_REQ_IR_ASSET,
)

ALL_PROMPT_ASSETS = ACTIVE_PROMPT_ASSETS + STAGE0_PROMPT_ASSETS


def _prompt_files():
    return resources.files("concplan.prompts")


def _read(name: str) -> str:
    return _prompt_files().joinpath(name).read_text(encoding="utf-8")


def prompt_asset_record(*, include_stage0: bool = False) -> dict[str, str]:
    """Return ``{filename: sha256}`` for bundled prompt assets."""
    files = _prompt_files()
    names = ALL_PROMPT_ASSETS if include_stage0 else ACTIVE_PROMPT_ASSETS
    out: dict[str, str] = {}
    for name in names:
        data = files.joinpath(name).read_bytes()
        out[name] = sha256_bytes(data)
    return out


def scir_generation_system_prompt() -> str:
    """SCIR v5.0 generation prompt with lock_guard, while_wait, seq_hole, TypeHole, RwLock, and req tags."""
    return _read(SCIR_GENERATION_ASSET)


def hole_repair_system_prompt() -> str:
    """Hole-filling (SeqHole + TypeHole), Loop B hole-local repair, and Loop C escalation prompt."""
    return _read(HOLE_REPAIR_ASSET)


def anchor_synthesis_system_prompt() -> str:
    """Default Anchor Safe Rust synthesis prompt for `@fn_begin` functions and `Guarded_*` data guards."""
    return _read(ANCHOR_SYNTHESIS_ASSET)


def local_revision_system_prompt() -> str:
    """Function-scoped local CIR/SCIR revision prompt."""
    return _read(LOCAL_REVISION_ASSET)


def nl_to_clauses_system_prompt() -> str:
    """Stage 0.1 prompt: free-form NL -> grounded entities + atomic clauses R1..Rn."""
    return _read(NL_TO_CLAUSES_ASSET)


def clauses_to_contract_system_prompt() -> str:
    """Stage 0.2 isolated prompt: atomic clauses -> CTL/LTL verification contract."""
    return _read(CLAUSES_TO_CONTRACT_ASSET)


def clauses_to_req_ir_system_prompt() -> str:
    """Stage 0.4 prompt: atomic clauses + contract -> concir-req-ir/1 Requirement Net."""
    return _read(CLAUSES_TO_REQ_IR_ASSET)


# Clean aliases for convenience
generation_system_prompt = scir_generation_system_prompt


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
