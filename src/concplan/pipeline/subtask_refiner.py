"""Event-B-inspired per-subtask stepwise code refinement engine (Stage 3-4)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from ..code_verify.ast_purity import AstHolePurityPlugin
from ..code_verify.conformance import fn_holes_of, holes_of, type_holes_of
from ..code_verify.o3_data_guard import O3DataGuardPlugin
from ..code_verify.spn_mir import (
    _detect_spn_toolchain,
    _inject_toolchain_runtime_env,
    attribute_rustc_errors_to_holes,
)
from ..core.toolchain import find_spn
from ..code_verify.holes import (
    augment_codegen_map_with_hole_ranges,
    fill_holes_marked,
    fn_hole_meta_index,
    hole_meta_index,
    type_hole_meta_index,
)
from ..code_verify.static_verify import (
    CompositeStaticVerifier,
    SpnMirRefinementPlugin,
    StaticVerificationReport,
    StaticViolation,
)
from ..core.llm_trace import LlmTraceRecorder
from ..core.providers import CandidateProvider, CandidateRequest
from ..planning.models import SubtaskSpec
from .fill_prompts import build_hole_fill_prompt, build_hole_repair_prompt, parse_hole_reply
from .manifest import E2EResult, EscalationEvent


@dataclass
class CodeSubtask:
    """Concrete hole subset paired with one decomposed intent subtask."""

    subtask_id: str
    title: str
    kind: str  # "domain_types" | "concurrent_role" | "coordinator"
    target_role: str | None
    intra_task_logic: str
    inter_task_protocol: str
    goals: list[str] = field(default_factory=list)
    hole_entries: list[dict[str, Any]] = field(default_factory=list)
    hole_ids: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "subtask_id": self.subtask_id,
            "title": self.title,
            "kind": self.kind,
            "target_role": self.target_role,
            "hole_ids": list(self.hole_ids),
            "goals": list(self.goals),
        }


def _norm_ident(name: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def _fn_name_from_entry(entry: dict[str, Any]) -> str:
    fn = str(entry.get("function") or "")
    if fn:
        return fn
    fqn = str(entry.get("fqn") or "")
    if "::" in fqn:
        return fqn.split("::")[-1]
    return fqn


def _is_entry_role(fn_name: str, spec: SubtaskSpec) -> bool:
    n_fn = _norm_ident(fn_name)
    if not n_fn:
        return False
    if spec.target_functions:
        return any(
            n_fn == _norm_ident(tf.rsplit("::", 1)[-1])
            for tf in spec.target_functions
            if _norm_ident(tf.rsplit("::", 1)[-1])
        )
    fn_low = fn_name.strip().lower()
    for cand in (spec.name, spec.title):
        if not cand:
            continue
        if n_fn == _norm_ident(cand) or fn_low in re.findall(r"[a-z0-9]+", cand.lower()):
            return True
    return False


def plan_code_subtasks(
    skeleton_dir: Path,
    subtasks: list[SubtaskSpec] | None = None,
) -> list[CodeSubtask]:
    """Partition skeleton ``TypeHole`` + ``FnHole`` / ``SeqHole`` entries into ordered subtasks."""
    type_holes = list(type_holes_of(skeleton_dir))
    fn_holes = list(fn_holes_of(skeleton_dir))
    seq_holes = list(holes_of(skeleton_dir))

    # Group role holes by (module, function) preserving skeleton declaration order.
    fn_groups: dict[str, list[dict[str, Any]]] = {}
    fn_order: list[str] = []
    for fh in fn_holes:
        fn_name = _fn_name_from_entry(fh)
        if fn_name not in fn_groups:
            fn_groups[fn_name] = []
            fn_order.append(fn_name)
        fn_groups[fn_name].append(fh)
    for sh in seq_holes:
        fn_name = _fn_name_from_entry(sh) or "main"
        if fn_name not in fn_groups:
            fn_groups[fn_name] = []
            fn_order.append(fn_name)
        fn_groups[fn_name].append(sh)

    planned: list[CodeSubtask] = []
    assigned_type_holes = False
    assigned_fn_names: set[str] = set()

    specs = list(subtasks or [])
    for spec in specs:
        if spec.kind == "domain_types":
            if not assigned_type_holes and type_holes:
                assigned_type_holes = True
                planned.append(
                    CodeSubtask(
                        subtask_id=spec.id,
                        title=spec.title or spec.name,
                        kind="domain_types",
                        target_role=", ".join(spec.target_types) if spec.target_types else spec.name,
                        intra_task_logic=spec.intra_task_logic,
                        inter_task_protocol=spec.inter_task_protocol,
                        goals=list(spec.goals),
                        hole_entries=list(type_holes),
                        hole_ids=[str(h["id"]) for h in type_holes],
                    )
                )
            continue

        matched_entries: list[dict[str, Any]] = []
        matched_names: list[str] = []
        for fn_name in fn_order:
            if fn_name in assigned_fn_names:
                continue
            if _is_entry_role(fn_name, spec):
                matched_entries.extend(fn_groups[fn_name])
                assigned_fn_names.add(fn_name)
                matched_names.append(fn_name)

        if matched_entries:
            planned.append(
                CodeSubtask(
                    subtask_id=spec.id,
                    title=spec.title or spec.name,
                    kind=spec.kind,
                    target_role=", ".join(matched_names) if matched_names else (spec.name or None),
                    intra_task_logic=spec.intra_task_logic,
                    inter_task_protocol=spec.inter_task_protocol,
                    goals=list(spec.goals),
                    hole_entries=matched_entries,
                    hole_ids=[str(h["id"]) for h in matched_entries],
                )
            )

    # Ensure T1 domain_types runs FIRST if skeleton has TypeHoles not claimed yet.
    if not assigned_type_holes and type_holes:
        planned.insert(
            0,
            CodeSubtask(
                subtask_id="T1",
                title="Domain schema and trait bounds",
                kind="domain_types",
                target_role="shared_domain",
                intra_task_logic="Define typed domain structs deriving Send + Sync + Clone + Default",
                inter_task_protocol="Shared immutable/guarded types exported via src/domain.rs",
                goals=[],
                hole_entries=list(type_holes),
                hole_ids=[str(h["id"]) for h in type_holes],
            ),
        )

    # Append any leftover worker/coordinator functions not matched to an explicit SubtaskSpec.
    next_idx = len(planned) + 1
    for fn_name in fn_order:
        if fn_name in assigned_fn_names:
            continue
        entries = fn_groups[fn_name]
        if not entries:
            continue
        planned.append(
            CodeSubtask(
                subtask_id=f"T{next_idx}",
                title=f"Concurrent role `{fn_name}`",
                kind="coordinator" if fn_name == "main" else "concurrent_role",
                target_role=fn_name,
                intra_task_logic=f"Implement `{fn_name}` local computation and state updates",
                inter_task_protocol="Adhere to explicit Shared lock/channel/condvar/atomic protocol steps",
                goals=[],
                hole_entries=list(entries),
                hole_ids=[str(h["id"]) for h in entries],
            )
        )
        next_idx += 1

    return planned


def build_subtask_fill_prompt(
    skeleton_dir: Path,
    requirements: str,
    subtask: CodeSubtask,
    *,
    verified_domain_rs: str | None = None,
) -> str:
    """Wrap subtask focus metadata around the hole-fill prompt for one refinement step."""
    subtask_block = "\n".join(
        [
            "<active_subtask>",
            f"id: {subtask.subtask_id}",
            f"title: {subtask.title}",
            f"kind: {subtask.kind}",
            f"target_role: {subtask.target_role or 'shared'}",
            f"target_holes: {', '.join(subtask.hole_ids)}",
            f"intra_task_logic: {subtask.intra_task_logic}",
            f"inter_task_protocol: {subtask.inter_task_protocol}",
            f"goals: {', '.join(subtask.goals) if subtask.goals else 'preserve safety and deadlock freedom'}",
            "Implement ONLY `target_holes` for this subtask; leave all other functions/holes untouched.",
            "</active_subtask>",
            "",
            requirements.strip(),
        ]
    )
    return build_hole_fill_prompt(
        skeleton_dir,
        subtask_block,
        hole_ids=list(subtask.hole_ids),
        verified_domain_rs=verified_domain_rs,
    )


def check_crate_compiles(
    skeleton_dir: Path,
    filled_dir: Path,
    *,
    cmap: dict[str, Any],
    spn_binary: str | Path | None = None,
    timeout_s: float = 90.0,
) -> StaticVerificationReport:
    """Run fast ``cargo check`` (without SPN MIR instrumentation) for intra-task compile feedback."""
    del skeleton_dir
    cargo_toml = Path(filled_dir) / "Cargo.toml"
    if not cargo_toml.is_file():
        return StaticVerificationReport(
            status="pass",
            plugin="intra_task_cargo_check",
            checks={"cargo_check": True},
        )

    env = os.environ.copy()
    resolved_spn = find_spn(spn_binary)
    if resolved_spn is not None:
        toolchain = _detect_spn_toolchain(resolved_spn, None)
        _inject_toolchain_runtime_env(env, toolchain)
    env.pop("RUSTC_WRAPPER", None)

    cmd = ["cargo", "check", "--offline"]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(filled_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=timeout_s,
        )
    except FileNotFoundError:
        return StaticVerificationReport(
            status="error",
            plugin="intra_task_cargo_check",
            checks={"cargo_check": False},
            violations=[
                StaticViolation(
                    plugin="intra_task_cargo_check",
                    obligation="O0_compile",
                    kind="missing_cargo",
                    message="cargo executable not found on PATH; cannot verify intra-task compilation",
                )
            ],
            error="cargo executable not found on PATH",
            metadata={"missing_tool": "cargo"},
        )
    except subprocess.TimeoutExpired:
        return StaticVerificationReport(
            status="fail_refinement",
            plugin="intra_task_cargo_check",
            checks={"cargo_check": False},
            error=f"cargo check timed out after {timeout_s}s",
        )

    if proc.returncode == 0:
        return StaticVerificationReport(
            status="pass",
            plugin="intra_task_cargo_check",
            checks={"cargo_check": True},
        )

    combined = "\n".join([proc.stdout or "", proc.stderr or ""]).strip()
    violations = attribute_rustc_errors_to_holes(
        combined,
        plugin_name="intra_task_cargo_check",
        hole_ranges=cmap.get("hole_ranges") or {},
        hole_meta=hole_meta_index(cmap),
        fn_hole_ranges=cmap.get("fn_hole_ranges") or {},
        fn_hole_meta=fn_hole_meta_index(cmap),
        type_hole_ranges=cmap.get("type_hole_ranges") or {},
        type_hole_meta=type_hole_meta_index(cmap),
    )
    if not violations:
        violations = [
            StaticViolation(
                plugin="intra_task_cargo_check",
                obligation="O2_refinement",
                kind="cargo_compile_error",
                message=f"cargo check failed:\n{combined[-1200:]}",
            )
        ]

    has_hole = any(v.hole_id is not None for v in violations)
    return StaticVerificationReport(
        status="fail_hole" if has_hole else "fail_skeleton",
        plugin="intra_task_cargo_check",
        violations=violations,
        checks={"cargo_check": False},
        error=f"cargo check exited with {proc.returncode}",
    )


def _run_intra_task_gate(
    *,
    skeleton_dir: Path,
    filled_dir: Path,
    cmap_path: Path,
    cmap: dict[str, Any],
    current_fills: dict[str, str],
    implemented_holes: set[str],
    run_cargo_check: bool,
    spn_binary: str | Path | None = None,
) -> StaticVerificationReport:
    """Check O1 purity (scoped), O3 data guards (scoped), and optional fast ``cargo check``."""
    violations: list[StaticViolation] = []
    checks: dict[str, bool] = {}

    purity_rep = AstHolePurityPlugin().verify(
        skeleton_dir=skeleton_dir,
        filled_dir=filled_dir,
        codegen_map_path=cmap_path,
        fills=current_fills,
    )
    scoped_purity = [
        v for v in purity_rep.violations
        if v.hole_id is None or v.hole_id in implemented_holes
    ]
    violations.extend(scoped_purity)
    checks["purity"] = not scoped_purity

    o3_rep = O3DataGuardPlugin(target_anchors=implemented_holes).verify(
        skeleton_dir=skeleton_dir,
        filled_dir=filled_dir,
        codegen_map_path=cmap_path,
        fills=current_fills,
    )
    violations.extend(o3_rep.violations)
    checks["data_guards"] = not o3_rep.violations

    if run_cargo_check:
        cc_rep = check_crate_compiles(
            skeleton_dir,
            filled_dir,
            cmap=cmap,
            spn_binary=spn_binary,
        )
        scoped_cc = [
            v for v in cc_rep.violations
            if v.hole_id is None or v.hole_id in implemented_holes
        ]
        # Preserve any unattributed compile errors so real syntax errors are never dropped.
        violations.extend(scoped_cc)
        checks["cargo_check"] = cc_rep.ok

    if not violations and all(checks.values()):
        return StaticVerificationReport(
            status="pass",
            plugin="intra_task_gate",
            checks=checks,
            metadata={"implemented_holes": sorted(implemented_holes)},
        )

    has_hole_error = any(
        v.hole_id is not None and v.obligation in ("O1_purity", "O2_refinement")
        for v in violations
    )
    has_non_hole = any(v.hole_id is None for v in violations)
    if has_hole_error:
        status = "fail_hole"
    elif any(v.hole_id is not None for v in violations):
        status = "fail_refinement"
    elif has_non_hole:
        status = "fail_skeleton"
    else:
        status = "fail_refinement"

    return StaticVerificationReport(
        status=status,
        plugin="intra_task_gate",
        violations=violations,
        checks=checks,
        error=f"intra-task verification failed ({status})",
        metadata={"implemented_holes": sorted(implemented_holes)},
    )


def _should_run_cargo_check(verifier: CompositeStaticVerifier) -> bool:
    for plugin in getattr(verifier, "plugins", []):
        if isinstance(plugin, SpnMirRefinementPlugin) or getattr(plugin, "name", "") == "spn_mir_refinement":
            return True
    return False


def _spn_binary_from_verifier(verifier: CompositeStaticVerifier) -> str | Path | None:
    for plugin in getattr(verifier, "plugins", []):
        if isinstance(plugin, SpnMirRefinementPlugin):
            return plugin.spn_binary
    return None


def run_stepwise_subtask_refinement(
    *,
    epoch: int,
    skeleton_dir: Path,
    filled_dir: Path,
    requirements: str,
    contract: dict[str, Any],
    last_verified_text: str,
    subtasks: list[SubtaskSpec] | None,
    all_hole_entries: list[dict[str, Any]],
    hole_prov: CandidateProvider,
    verifier: CompositeStaticVerifier,
    max_hole_rounds: int,
    result: E2EResult,
    recorder: LlmTraceRecorder,
    propose_fn: Callable[..., Any],
    run_intra_cargo_check: bool | None = None,
) -> tuple[str, str | None, EscalationEvent | None, dict[str, Any] | None, dict[str, str]]:
    """Fill and intra-task verify skeleton holes subtask-by-subtask (T1 domain -> T2..Tm roles)."""
    planned = plan_code_subtasks(skeleton_dir, subtasks)
    if not planned:
        if filled_dir.exists():
            shutil.rmtree(filled_dir)
        shutil.copytree(skeleton_dir, filled_dir)
        cmap_path = filled_dir / "codegen_filled.json"
        last_cg = augment_codegen_map_with_hole_ranges(skeleton_dir, filled_dir, {}, out_path=cmap_path)
        return "ok", None, None, last_cg, {}

    valid_hole_ids = {str(h["id"]) for h in all_hole_entries}
    current_fills: dict[str, str] = {}
    implemented_holes: set[str] = set()
    last_codegen_filled: dict[str, Any] | None = None
    do_cargo_check = _should_run_cargo_check(verifier) if run_intra_cargo_check is None else bool(run_intra_cargo_check)
    spn_bin = _spn_binary_from_verifier(verifier)

    for subtask in planned:
        verified_domain_rs: str | None = None
        if subtask.kind != "domain_types":
            domain_rs_path = filled_dir / "src" / "domain.rs"
            if domain_rs_path.is_file():
                verified_domain_rs = domain_rs_path.read_text(encoding="utf-8")

        prompt_text = build_subtask_fill_prompt(
            skeleton_dir,
            requirements,
            subtask,
            verified_domain_rs=verified_domain_rs,
        )
        stage_fill = f"hole_fill_epoch{epoch}_{subtask.subtask_id}"
        hole_req = CandidateRequest(
            requirements=prompt_text,
            contract=contract,
            feedback=None,
            attempt=1,
            current_program=last_verified_text,
        )
        hole_resp = propose_fn(hole_prov, hole_req, recorder=recorder, stage=stage_fill)
        fill_rec: dict[str, Any] = {
            "epoch": epoch,
            "round": 0,
            "subtask_id": subtask.subtask_id,
            "kind": f"subtask_fill:{subtask.kind}",
            "target_holes": list(subtask.hole_ids),
            "source": hole_resp.source,
        }
        result.hole_rounds.append(fill_rec)
        if hole_resp.error:
            result.subtask_reports.append({
                "subtask_id": subtask.subtask_id,
                "title": subtask.title,
                "kind": subtask.kind,
                "hole_ids": list(subtask.hole_ids),
                "status": "failed",
                "rounds_used": 0,
                "error": f"hole provider error: {hole_resp.error}",
            })
            return "failed", f"hole provider error: {hole_resp.error}", None, last_codegen_filled, current_fills

        parsed_fills, esc = parse_hole_reply(hole_resp.text)
        if esc is not None:
            fill_rec["result"] = "escalate"
            fill_rec["escalation"] = esc
            escalate_now = EscalationEvent(
                index=len(result.escalations) + 1,
                source="hole_provider_explicit",
                reason=esc["reason"],
                module=esc.get("module"),
                offending_holes=list(subtask.hole_ids),
                req_clauses=sorted({str(r) for h in subtask.hole_entries for r in (h.get("req") or [])}),
            )
            recorder.attach_last_verifier_outcome(status="escalate", feedback={"reason": esc["reason"]}, stage=stage_fill)
            result.subtask_reports.append({
                "subtask_id": subtask.subtask_id,
                "title": subtask.title,
                "kind": subtask.kind,
                "hole_ids": list(subtask.hole_ids),
                "status": "escalated",
                "rounds_used": 1,
                "error": esc["reason"],
            })
            return "escalate", None, escalate_now, last_codegen_filled, current_fills

        if parsed_fills is None:
            recorder.attach_last_verifier_outcome(status="parse_error", feedback="hole provider returned invalid JSON", stage=stage_fill)
            result.subtask_reports.append({
                "subtask_id": subtask.subtask_id,
                "title": subtask.title,
                "kind": subtask.kind,
                "hole_ids": list(subtask.hole_ids),
                "status": "failed",
                "rounds_used": 1,
                "error": "hole provider returned invalid JSON",
            })
            return "failed", "hole provider returned invalid JSON", None, last_codegen_filled, current_fills

        subtask_target_set = set(subtask.hole_ids)
        filtered = {
            k: v for k, v in parsed_fills.items()
            if k in subtask_target_set or (k in valid_hole_ids and k not in current_fills)
        }
        if not filtered:
            filtered = {k: v for k, v in parsed_fills.items() if k in valid_hole_ids}
        current_fills.update(filtered)
        implemented_holes.update(subtask_target_set)
        implemented_holes.update(filtered.keys())

        fill_rec["result"] = "filled"
        fill_rec["applied"] = sorted(filtered.keys())

        fill_info = fill_holes_marked(skeleton_dir, filled_dir, current_fills)
        cmap_path = Path(fill_info["codegen_filled_path"])
        last_codegen_filled = json.loads(cmap_path.read_text(encoding="utf-8"))

        gate_rep = _run_intra_task_gate(
            skeleton_dir=skeleton_dir,
            filled_dir=filled_dir,
            cmap_path=cmap_path,
            cmap=last_codegen_filled,
            current_fills=current_fills,
            implemented_holes=implemented_holes,
            run_cargo_check=do_cargo_check,
            spn_binary=spn_bin,
        )
        recorder.attach_last_verifier_outcome(
            status=gate_rep.status,
            feedback={"subtask_id": subtask.subtask_id, "offending_holes": gate_rep.offending_holes},
            stage=stage_fill,
        )

        repair_round = 0
        while not gate_rep.ok and repair_round < max_hole_rounds:
            offending = [h for h in gate_rep.offending_holes if h in implemented_holes]
            if not offending:
                break
            repair_round += 1
            stage_rep = f"hole_repair_epoch{epoch}_{subtask.subtask_id}_r{repair_round}"
            repair_prompt = build_hole_repair_prompt(
                skeleton_dir,
                requirements,
                offending,
                current_fills,
                gate_rep.violations,
                verified_domain_rs=verified_domain_rs,
            )
            rep_req = CandidateRequest(
                requirements=repair_prompt,
                contract=contract,
                feedback=json.dumps([v.as_dict() for v in gate_rep.violations], indent=2),
                attempt=repair_round + 1,
                current_program=last_verified_text,
            )
            rep_resp = propose_fn(hole_prov, rep_req, recorder=recorder, stage=stage_rep)
            rep_rec: dict[str, Any] = {
                "epoch": epoch,
                "round": repair_round,
                "subtask_id": subtask.subtask_id,
                "kind": f"subtask_repair:{subtask.kind}",
                "target_holes": list(offending),
                "source": rep_resp.source,
            }
            result.hole_rounds.append(rep_rec)
            if rep_resp.error:
                result.subtask_reports.append({
                    "subtask_id": subtask.subtask_id,
                    "title": subtask.title,
                    "kind": subtask.kind,
                    "hole_ids": list(subtask.hole_ids),
                    "status": "failed",
                    "rounds_used": repair_round + 1,
                    "error": f"hole repair provider error: {rep_resp.error}",
                })
                return "failed", f"hole repair provider error: {rep_resp.error}", None, last_codegen_filled, current_fills

            parsed_rep, rep_esc = parse_hole_reply(rep_resp.text)
            if rep_esc is not None:
                rep_rec["result"] = "escalate"
                rep_rec["escalation"] = rep_esc
                escalate_now = EscalationEvent(
                    index=len(result.escalations) + 1,
                    source="hole_provider_explicit",
                    reason=rep_esc["reason"],
                    module=rep_esc.get("module"),
                    offending_holes=list(offending),
                    req_clauses=sorted({r for v in gate_rep.violations for r in v.req_clauses}),
                    violations=[v.as_dict() for v in gate_rep.violations],
                )
                recorder.attach_last_verifier_outcome(status="escalate", feedback={"reason": rep_esc["reason"]}, stage=stage_rep)
                result.subtask_reports.append({
                    "subtask_id": subtask.subtask_id,
                    "title": subtask.title,
                    "kind": subtask.kind,
                    "hole_ids": list(subtask.hole_ids),
                    "status": "escalated",
                    "rounds_used": repair_round + 1,
                    "error": rep_esc["reason"],
                })
                return "escalate", None, escalate_now, last_codegen_filled, current_fills

            if parsed_rep is None:
                rep_rec["result"] = "parse_error"
                recorder.attach_last_verifier_outcome(status="parse_error", feedback="invalid JSON in hole repair reply", stage=stage_rep)
                result.subtask_reports.append({
                    "subtask_id": subtask.subtask_id,
                    "title": subtask.title,
                    "kind": subtask.kind,
                    "hole_ids": list(subtask.hole_ids),
                    "status": "failed",
                    "rounds_used": repair_round + 1,
                    "error": "hole repair returned invalid JSON",
                })
                return "failed", "hole repair returned invalid JSON", None, last_codegen_filled, current_fills

            rep_applied = {k: v for k, v in parsed_rep.items() if k in offending}
            current_fills.update(rep_applied)
            rep_rec["result"] = "repaired"
            rep_rec["applied"] = sorted(rep_applied.keys())

            fill_info = fill_holes_marked(skeleton_dir, filled_dir, current_fills)
            cmap_path = Path(fill_info["codegen_filled_path"])
            last_codegen_filled = json.loads(cmap_path.read_text(encoding="utf-8"))

            gate_rep = _run_intra_task_gate(
                skeleton_dir=skeleton_dir,
                filled_dir=filled_dir,
                cmap_path=cmap_path,
                cmap=last_codegen_filled,
                current_fills=current_fills,
                implemented_holes=implemented_holes,
                run_cargo_check=do_cargo_check,
                spn_binary=spn_bin,
            )
            recorder.attach_last_verifier_outcome(
                status=gate_rep.status,
                feedback={"subtask_id": subtask.subtask_id, "offending_holes": gate_rep.offending_holes},
                stage=stage_rep,
            )

        if not gate_rep.ok:
            offending = [h for h in gate_rep.offending_holes if h in implemented_holes] or list(subtask.hole_ids)
            escalate_now = EscalationEvent(
                index=len(result.escalations) + 1,
                source="hole_repair_exhausted" if gate_rep.offending_holes else "refinement_non_hole",
                reason=(
                    f"subtask {subtask.subtask_id} ({subtask.title}) intra-task verification failed "
                    f"after {repair_round} repair round(s): {gate_rep.error or gate_rep.status}"
                ),
                module=None,
                offending_holes=offending,
                req_clauses=sorted({r for v in gate_rep.violations for r in v.req_clauses}),
                violations=[v.as_dict() for v in gate_rep.violations],
            )
            result.subtask_reports.append({
                "subtask_id": subtask.subtask_id,
                "title": subtask.title,
                "kind": subtask.kind,
                "hole_ids": list(subtask.hole_ids),
                "status": "escalated",
                "rounds_used": repair_round + 1,
                "checks": dict(gate_rep.checks),
                "error": escalate_now.reason,
            })
            return "escalate", None, escalate_now, last_codegen_filled, current_fills

        result.subtask_reports.append({
            "subtask_id": subtask.subtask_id,
            "title": subtask.title,
            "kind": subtask.kind,
            "hole_ids": list(subtask.hole_ids),
            "status": "intra_task_passed",
            "verification_scope": "intra_task_module_local",
            "global_o2_o3_verified": False,
            "rounds_used": repair_round + 1,
            "checks": dict(gate_rep.checks),
        })

    return "ok", None, None, last_codegen_filled, current_fills
