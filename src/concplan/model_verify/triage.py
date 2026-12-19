"""Loop A diagnostic triage, causal-trace TraceMap folding, deterministic lock repair pre-pass, and local SCIR revision prompts."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.concir_client import ConcirClient, ConcirResult
from .runner import ModelVerificationOutcome, verify_model_candidate


@dataclass
class TriageSummary:
    """Structured triage result extracted from a failed Loop A verification."""

    triage_category: str
    can_deterministic_repair: bool
    implicated_functions: list[str] = field(default_factory=list)
    causal_trace: list[dict[str, Any]] = field(default_factory=list)
    summary_note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "triage_category": self.triage_category,
            "can_deterministic_repair": self.can_deterministic_repair,
            "implicated_functions": list(self.implicated_functions),
            "causal_trace": list(self.causal_trace),
            "summary_note": self.summary_note,
        }


def _build_trace_map_lookup(trace_map: dict[str, Any] | None) -> dict[tuple[str, str], dict[str, Any]]:
    """Index TraceMap rows by ``(module::function, cir_sid)`` for causal folding."""
    index: dict[tuple[str, str], dict[str, Any]] = {}
    if not isinstance(trace_map, dict):
        return index
    for key in ("mappings", "entries", "steps", "statements"):
        rows = trace_map.get(key)
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            fn = str(row.get("function") or "")
            mod = str(row.get("module") or "")
            if fn and "::" not in fn and mod:
                fn = f"{mod}::{fn}"
            for sid_key in ("cir_sid", "sid"):
                sid = row.get(sid_key)
                if fn and sid:
                    index[(fn, str(sid))] = row
    return index


def _fold_causal_step(step: dict[str, Any], tm_lookup: dict[tuple[str, str], dict[str, Any]]) -> dict[str, Any]:
    out = dict(step)
    fn = str(step.get("function") or "")
    sid = str(step.get("sid") or "")
    if "::" in fn and sid:
        row = tm_lookup.get((fn, sid))
    else:
        row = None
        if sid:
            for (r_fn, r_sid), candidate in tm_lookup.items():
                if r_sid == sid and (not fn or r_fn.endswith(f"::{fn}") or r_fn == fn):
                    row = candidate
                    break
    if row:
        scir_id = row.get("structured_id") or row.get("scir_id") or row.get("block_id")
        if scir_id:
            out["scir_id"] = scir_id
        if row.get("scir_kind"):
            out["scir_kind"] = row["scir_kind"]
    return out


def triage_verification_failure(ver: ModelVerificationOutcome) -> TriageSummary:
    """Classify a Loop A verification failure using backend `triage_category` and `causal_trace`."""
    tm_lookup = _build_trace_map_lookup(ver.trace_map)
    implicated: list[str] = []
    seen_funcs: set[str] = set()
    folded_trace: list[dict[str, Any]] = []
    categories: list[str] = []
    messages: list[str] = []

    def _push_fn(fn: Any) -> None:
        if not fn:
            return
        s = str(fn).strip()
        if s and s not in seen_funcs:
            seen_funcs.add(s)
            implicated.append(s)

    if ver.explore_res is not None and isinstance(ver.explore_res.payload, dict):
        diags = ver.explore_res.payload.get("diagnostics") or []
        for diag in diags:
            if not isinstance(diag, dict):
                continue
            cat = diag.get("triage_category")
            if cat:
                categories.append(str(cat))
            msg = diag.get("message")
            if msg:
                messages.append(str(msg))
            for st in diag.get("cir_statements") or []:
                if isinstance(st, dict):
                    mod = st.get("module")
                    fn = st.get("function")
                    if fn and mod and "::" not in str(fn):
                        _push_fn(f"{mod}::{fn}")
                    elif fn:
                        _push_fn(fn)
            for blk in diag.get("blocked") or []:
                if isinstance(blk, dict):
                    _push_fn(blk.get("function"))
            for step in diag.get("causal_trace") or []:
                if isinstance(step, dict):
                    folded = _fold_causal_step(step, tm_lookup)
                    folded_trace.append(folded)
                    _push_fn(folded.get("function"))

    if ver.design_res is not None and isinstance(ver.design_res.payload, dict):
        if not categories:
            categories.append("design_refinement_mismatch")
        for v in ver.design_res.payload.get("violations") or []:
            if isinstance(v, dict):
                _push_fn(v.get("function"))
                if v.get("message"):
                    messages.append(str(v["message"]))

    if ver.decision and "unknown" in ver.decision:
        categories = ["bounded_truncation_unknown"]
        if not messages:
            messages.append(
                "Model exploration was truncated before fixpoint; increase analysis bounds or fix state explosion without weakening goals."
            )
    elif not categories:
        if ver.decision == "check_invalid":
            categories.append("schema_validation_error")
        elif ver.decision == "cross_module_lock_cycle":
            categories.append("lock_order_deadlock")
        else:
            categories.append(ver.decision or "unknown_failure")

    primary = categories[0]
    can_det = primary == "lock_order_deadlock"
    return TriageSummary(
        triage_category=primary,
        can_deterministic_repair=can_det,
        implicated_functions=implicated,
        causal_trace=folded_trace,
        summary_note="; ".join(messages[:3]),
    )


def _extract_repaired_program(repair_res: ConcirResult) -> dict[str, Any] | None:
    if isinstance(repair_res.payload, dict):
        prog = repair_res.payload.get("accepted_program") or repair_res.payload.get("repaired_program")
        if isinstance(prog, str):
            try:
                prog = json.loads(prog)
            except json.JSONDecodeError:
                prog = None
        if isinstance(prog, dict) and "modules" in prog:
            return prog
    if repair_res.artifact_path:
        ap = Path(repair_res.artifact_path)
        if ap.is_file():
            try:
                art = json.loads(ap.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return None
            prog = art.get("accepted_program") or art.get("repaired_program")
            if isinstance(prog, str):
                try:
                    prog = json.loads(prog)
                except json.JSONDecodeError:
                    prog = None
            if isinstance(prog, dict) and "modules" in prog:
                return prog
    return None


def try_deterministic_lock_repair(
    client: ConcirClient,
    program_path: Path,
    contract_path: Path,
    attempt_dir: Path,
    *,
    engine: str = "petri",
    run_summarize: bool = False,
    req_ir_path: Path | None = None,
) -> tuple[ConcirResult, ModelVerificationOutcome | None]:
    """Run ``concir-backend repair`` and re-verify the repaired candidate if produced."""
    repair_res = client.repair(program_path, contract_path, strategy="c")
    if not repair_res.is_semantic or repair_res.status != "repaired":
        return repair_res, None
    repaired_prog = _extract_repaired_program(repair_res)
    if repaired_prog is None:
        return repair_res, None

    det_dir = attempt_dir / "deterministic-repair"
    det_dir.mkdir(parents=True, exist_ok=True)
    det_path = det_dir / "repaired.cir.json"
    det_path.write_text(json.dumps(repaired_prog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    repaired_ver = verify_model_candidate(
        client=client,
        program_dict=repaired_prog,
        program_path=det_path,
        contract_path=contract_path,
        attempt_dir=det_dir,
        engine=engine,
        run_summarize=run_summarize,
        req_ir_path=req_ir_path,
    )
    if repaired_ver.accepted:
        return repair_res, repaired_ver
    return repair_res, None


def build_local_scir_revision_prompt(
    program_dict: dict[str, Any],
    triage: TriageSummary,
    feedback: dict[str, Any],
    requirements: str,
    contract: dict[str, Any],
) -> str:
    """Build a function-scoped local SCIR/CIR revision context containing only implicated functions."""
    target_set = set(triage.implicated_functions)
    scoped_modules: list[dict[str, Any]] = []
    for mod in program_dict.get("modules") or []:
        if not isinstance(mod, dict):
            continue
        mod_name = str(mod.get("name") or "")
        matching_fns = []
        for fn in mod.get("functions") or []:
            if not isinstance(fn, dict):
                continue
            fn_name = str(fn.get("name") or "")
            fqn = f"{mod_name}::{fn_name}" if mod_name else fn_name
            if not target_set or fqn in target_set or fn_name in target_set:
                matching_fns.append(fn)
        if matching_fns or not target_set:
            scoped_modules.append({
                "name": mod_name,
                "resources": mod.get("resources") or [],
                "protection": mod.get("protection") or [],
                "functions": matching_fns,
            })

    payload = {
        "triage": triage.as_dict(),
        "implicated_scope": {
            "program": program_dict.get("program"),
            "entry": program_dict.get("entry"),
            "modules": scoped_modules,
        },
        "feedback": feedback,
    }
    return (
        "Revise ONLY the implicated functions shown below to resolve the reported concurrency defect.\n\n"
        "<requirements>\n"
        f"{requirements.strip()}\n"
        "</requirements>\n\n"
        "<contract>\n"
        f"{json.dumps(contract, ensure_ascii=False, indent=2)}\n"
        "</contract>\n\n"
        "<triage_and_scope>\n"
        f"{json.dumps(payload, ensure_ascii=False, indent=2)}\n"
        "</triage_and_scope>\n\n"
        "Output ONLY a JSON object with `{\"functions\": {\"mod::fn\": ...}, \"new_resources\": [], \"removed_resources\": []}`."
    )
