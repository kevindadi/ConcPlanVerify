"""Track A (Code-First) resilient FSM workflow: ANALYZE_CRATE -> TRIAGE -> PATCH -> VERIFY."""

from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.engine import ConcVerifyEngine, EngineResult, Verdict
from ..core.json_utils import extract_json, write_json
from ..core.models import normalize_token_usage
from ..core.providers import CandidateProvider, CandidateRequest
from .guards import (
    AntiOscillationGuard,
    BudgetGuard,
    MonotonicBestCheckpoint,
    RequirementPreservationGuard,
    canonical_crate_hash,
)
from .ledger import RunLedger, WorkflowState
from .router import Diagnosis, DiagnosticRouter

_RUST_FENCE_RE = re.compile(r"```(?:rust|rs)?\s*\n(.*?)```", re.DOTALL | re.IGNORECASE)


def _copy_crate_clean(src: Path, dst: Path) -> Path:
    src = src.expanduser().resolve()
    dst = dst.expanduser().resolve()
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(
        src,
        dst,
        ignore=shutil.ignore_patterns("target", ".git", "__pycache__", "concplan-out"),
    )
    return dst


def _snapshot_crate_sources(crate_dir: Path, *, max_chars: int = 12000) -> str:
    parts: list[str] = []
    src_dir = crate_dir / "src"
    if src_dir.is_dir():
        for rs in sorted(src_dir.rglob("*.rs")):
            rel = rs.relative_to(crate_dir).as_posix()
            content = rs.read_text(encoding="utf-8")
            parts.append(f"### {rel}\n```rust\n{content}\n```")
    joined = "\n\n".join(parts)
    if len(joined) > max_chars:
        return joined[:max_chars] + "\n... [truncated]"
    return joined


def _parse_crate_patch(text: str) -> tuple[dict[str, str], dict[str, Any] | None]:
    """Parse a provider reply into ``({rel_path: content}, optional_contract_override)``."""
    raw = (text or "").strip()
    if not raw:
        return {}, None
    try:
        parsed = json.loads(extract_json(raw))
    except json.JSONDecodeError:
        parsed = None

    if isinstance(parsed, dict):
        contract_override = parsed.get("contract") if isinstance(parsed.get("contract"), dict) else None
        if isinstance(parsed.get("files"), dict):
            return (
                {str(k): str(v) for k, v in parsed["files"].items() if isinstance(v, str)},
                contract_override,
            )
        if isinstance(parsed.get("code"), str):
            target = str(parsed.get("file") or "src/main.rs")
            return ({target: parsed["code"]}, contract_override)
        rs_entries = {
            str(k): str(v)
            for k, v in parsed.items()
            if isinstance(v, str) and (str(k).endswith(".rs") or str(k) == "Cargo.toml")
        }
        if rs_entries:
            return rs_entries, contract_override

    m = _RUST_FENCE_RE.search(raw)
    if m:
        return {"src/main.rs": m.group(1).strip() + "\n"}, None
    if "fn " in raw or "struct " in raw:
        return {"src/main.rs": raw + "\n"}, None
    return {}, None


def _apply_crate_files(crate_dir: Path, files: dict[str, str]) -> list[str]:
    written: list[str] = []
    root = crate_dir.resolve()
    for rel, content in files.items():
        norm = rel.replace("\\", "/")
        if not norm or norm.startswith("/") or Path(rel).is_absolute() or (len(norm) >= 2 and norm[1] == ":"):
            raise ValueError(f"refusing absolute or empty path in crate patch: {rel}")
        target = (root / norm).resolve()
        try:
            target.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"refusing to write outside crate directory: {rel}") from exc
        if target == root:
            raise ValueError(f"refusing to overwrite crate root directory: {rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        written.append(norm)
    return written


def _score_engine_result(res: EngineResult, diag: Diagnosis) -> tuple[tuple[int, int, int, int, int], set[str]]:
    compiles = diag.category != "compile_error" and res.verdict != Verdict.ERROR
    boundary_complete = bool(res.facts is not None and res.facts.soundness_boundary.complete)
    zero_static_errors = not bool(res.facts is not None and res.facts.has_static_violations)
    passed: set[str] = set()
    if compiles:
        passed.add("compiles")
    if boundary_complete:
        passed.add("boundary_complete")
    if zero_static_errors:
        passed.add("zero_static_errors")

    proto_pass = 0
    if res.protocol is not None:
        for p in res.protocol.properties:
            if str(p.get("outcome") or "").upper() == "PASS":
                proto_pass += 1
                passed.add(f"proto:{p.get('id') or proto_pass}")
    dom_pass = 0
    for row in res.domain:
        if row.verdict == "PASS":
            dom_pass += 1
            passed.add(f"domain:{row.id}:{row.function}:{row.exit or 'Normal'}")

    score = MonotonicBestCheckpoint.compute_score(
        compiles=compiles,
        boundary_complete=boundary_complete,
        zero_static_errors=zero_static_errors,
        protocol_pass_count=proto_pass,
        domain_pass_count=dom_pass,
    )
    return score, passed


@dataclass
class CodeFirstResult:
    """Structured output of Track A (Code-First) verification and optional iterative repair."""

    status: str  # verified | failed | unknown | oscillating | budget_exhausted
    verdict: str
    complete: bool
    crate_dir: str
    run_dir: str
    rounds: int
    init_status: str | None = None
    engine_result: EngineResult | None = None
    diagnosis: Diagnosis | None = None
    best_score: list[int] | None = None
    ledger_path: str | None = None
    state_path: str | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "track": "code_first",
            "status": self.status,
            "verdict": self.verdict,
            "complete": self.complete,
            "crate_dir": self.crate_dir,
            "run_dir": self.run_dir,
            "rounds": self.rounds,
            "init_status": self.init_status,
            "best_score": list(self.best_score) if self.best_score is not None else None,
            "diagnosis": self.diagnosis.as_dict() if self.diagnosis is not None else None,
            "engine_result": self.engine_result.as_dict() if self.engine_result is not None else None,
            "ledger_path": self.ledger_path,
            "state_path": self.state_path,
            "history": list(self.history),
            "error": self.error,
        }


def run_code_first_workflow(
    crate_dir: Path | str,
    *,
    out_dir: Path | str,
    contract: Path | str | dict[str, Any] | None = None,
    codegen_map: Path | str | dict[str, Any] | None = None,
    engine: ConcVerifyEngine | None = None,
    patch_provider: CandidateProvider | None = None,
    solver: str = "auto",
    require_init: bool = False,
    max_rounds: int = 4,
    max_wall_ms: int = 300_000,
    max_tokens: int = 200_000,
    in_place: bool = False,
    ledger: RunLedger | None = None,
) -> CodeFirstResult:
    """Run Track A Code-First verify (or iterative ANALYZE -> TRIAGE -> PATCH -> VERIFY)."""
    run_root = Path(out_dir).expanduser().resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    orig_crate = Path(crate_dir).expanduser().resolve()
    if not orig_crate.is_dir():
        raise FileNotFoundError(f"crate_dir does not exist: {orig_crate}")

    active_ledger = ledger or RunLedger(
        run_root,
        track="code_first",
        config={
            "crate_dir": str(orig_crate),
            "solver": solver,
            "require_init": bool(require_init),
            "max_rounds": int(max_rounds),
            "in_place": bool(in_place),
        },
    )

    if patch_provider is not None and not in_place:
        existing_work = active_ledger.checkpoint.artifacts.get("work_crate_dir")
        if existing_work and Path(existing_work).is_dir() and Path(existing_work).resolve() != orig_crate:
            work_crate = Path(existing_work).resolve()
        else:
            work_crate = _copy_crate_clean(orig_crate, run_root / "work_crate")
    else:
        work_crate = orig_crate

    # Materialize contract & codegen_map so resumed runs stay self-contained.
    contract_path: Path | None = None
    baseline_contract: dict[str, Any] | None = None
    if contract is not None:
        if isinstance(contract, dict):
            baseline_contract = dict(contract)
            contract_path = write_json(run_root / "contract.json", baseline_contract)
        else:
            cp = Path(contract).expanduser().resolve()
            baseline_contract = json.loads(cp.read_text(encoding="utf-8"))
            contract_path = write_json(run_root / "contract.json", baseline_contract)
    elif active_ledger.checkpoint.artifacts.get("contract_path"):
        cp = Path(active_ledger.checkpoint.artifacts["contract_path"])
        if cp.is_file():
            contract_path = cp
            baseline_contract = json.loads(cp.read_text(encoding="utf-8"))

    cmap_path: Path | None = None
    if codegen_map is not None:
        if isinstance(codegen_map, dict):
            cmap_path = write_json(run_root / "codegen_map.json", codegen_map)
        else:
            cmap_path = Path(codegen_map).expanduser().resolve()
    elif active_ledger.checkpoint.artifacts.get("codegen_map_path"):
        mp = Path(active_ledger.checkpoint.artifacts["codegen_map_path"])
        if mp.is_file():
            cmap_path = mp

    active_ledger.checkpoint.artifacts.update(
        {
            "orig_crate_dir": str(orig_crate),
            "work_crate_dir": str(work_crate),
            "contract_path": str(contract_path) if contract_path else None,
            "codegen_map_path": str(cmap_path) if cmap_path else None,
        }
    )
    active_ledger.save_checkpoint()

    eng = engine or ConcVerifyEngine(workdir=run_root / "engine")
    osc_guard = AntiOscillationGuard(active_ledger.checkpoint.visited_hashes)
    best_cp = MonotonicBestCheckpoint(
        best_score=active_ledger.checkpoint.best_score,
        best_snapshot=active_ledger.checkpoint.best_snapshot,
        best_passed_checks=(
            (active_ledger.checkpoint.best_snapshot or {}).get("passed_checks")
            if isinstance(active_ledger.checkpoint.best_snapshot, dict)
            else None
        ),
    )
    budget = BudgetGuard(
        max_stage_attempts={"analyze": max(1, int(max_rounds)), "patch": max(1, int(max_rounds))},
        max_wall_ms=max_wall_ms,
        max_tokens=max_tokens,
    )
    budget.total_wall_ms = active_ledger.checkpoint.total_wall_ms
    budget.total_tokens = active_ledger.checkpoint.total_tokens
    budget.stage_attempts.update(active_ledger.checkpoint.attempts)

    history: list[dict[str, Any]] = []
    active_solver = solver
    last_res: EngineResult | None = None
    last_diag: Diagnosis | None = None
    prior_rounds = int(active_ledger.checkpoint.attempts.get("analyze", 0))
    rounds_run = prior_rounds
    extra_feedback_notes: list[str] = []

    max_iters = 1 if patch_provider is None else max(1, int(max_rounds))
    for step_idx in range(1, max_iters + 1):
        b_status = budget.check_stage("analyze")
        if not b_status.allowed:
            active_ledger.record_transition(
                state=WorkflowState.HALTED_UNKNOWN,
                input_hash=canonical_crate_hash(work_crate),
                verdict=last_res.verdict.value if last_res else Verdict.UNKNOWN.value,
                diagnosis_category=last_diag.category if last_diag else "none",
                next_action="halt_budget_exhausted",
                detail={"reason": b_status.reason},
            )
            return CodeFirstResult(
                status="budget_exhausted",
                verdict=last_res.verdict.value if last_res else Verdict.UNKNOWN.value,
                complete=False,
                crate_dir=str(work_crate),
                run_dir=str(run_root),
                rounds=rounds_run,
                init_status=last_res.init_status if last_res else None,
                engine_result=last_res,
                diagnosis=last_diag,
                best_score=list(best_cp.best_score) if best_cp.best_score else None,
                ledger_path=str(active_ledger.ledger_path),
                state_path=str(active_ledger.state_path),
                history=history,
                error=b_status.reason,
            )

        round_idx = prior_rounds + step_idx
        rounds_run = round_idx
        crate_hash = canonical_crate_hash(work_crate)
        osc = osc_guard.check_and_record(crate_hash, step_id=active_ledger.checkpoint.step_id + 1)
        active_ledger.checkpoint.visited_hashes = list(osc_guard.visited_hashes)
        if osc.oscillating and step_idx > 1:
            active_ledger.record_transition(
                state=WorkflowState.FAILED,
                input_hash=crate_hash,
                verdict=last_res.verdict.value if last_res else Verdict.FAIL.value,
                diagnosis_category="oscillation",
                next_action="halt_oscillation",
                detail={"previous_step": osc.previous_step, "cycle_length": osc.cycle_length},
            )
            return CodeFirstResult(
                status="oscillating",
                verdict=last_res.verdict.value if last_res else Verdict.FAIL.value,
                complete=False,
                crate_dir=str(work_crate),
                run_dir=str(run_root),
                rounds=rounds_run,
                init_status=last_res.init_status if last_res else None,
                engine_result=last_res,
                diagnosis=last_diag,
                best_score=list(best_cp.best_score) if best_cp.best_score else None,
                ledger_path=str(active_ledger.ledger_path),
                state_path=str(active_ledger.state_path),
                history=history,
                error=osc.feedback,
            )

        round_dir = run_root / f"round_{round_idx:02d}"
        eng_res = eng.analyze_crate(
            work_crate,
            contract=contract_path,
            codegen_map=cmap_path,
            solver=active_solver,
            query_dir=round_dir / "queries",
            require_init=require_init,
            out_path=round_dir / "sync_ir.json",
        )
        diag = DiagnosticRouter.classify(eng_res, current_solver=active_solver)

        # Fallback solver retry once (z3 -> cvc5) before halting
        if diag.category == "solver_unavailable_or_timeout" and diag.suggested_solver:
            fallback_solver = diag.suggested_solver
            eng_fb = eng.analyze_crate(
                work_crate,
                contract=contract_path,
                codegen_map=cmap_path,
                solver=fallback_solver,
                query_dir=round_dir / "queries_fallback",
                require_init=require_init,
                out_path=round_dir / "sync_ir_fallback.json",
            )
            diag_fb = DiagnosticRouter.classify(eng_fb, current_solver=fallback_solver)
            if diag_fb.category != "solver_unavailable_or_timeout":
                active_solver = fallback_solver
                eng_res = eng_fb
                diag = diag_fb

        score, passed_checks = _score_engine_result(eng_res, diag)
        cp_update = best_cp.evaluate(
            score,
            {"round": round_idx, "crate_hash": crate_hash, "passed_checks": sorted(passed_checks)},
            passed_checks=passed_checks,
        )
        active_ledger.checkpoint.best_score = list(best_cp.best_score) if best_cp.best_score else None
        active_ledger.checkpoint.best_snapshot = best_cp.best_snapshot
        budget.record("analyze", wall_ms=eng_res.wall_ms, had_error=eng_res.verdict == Verdict.ERROR)

        last_res = eng_res
        last_diag = diag
        history.append(
            {
                "round": round_idx,
                "crate_hash": crate_hash,
                "verdict": eng_res.verdict.value,
                "complete": eng_res.complete,
                "init_status": eng_res.init_status,
                "score": list(score),
                "regressed": cp_update.regressed,
                "regressed_checks": cp_update.regressed_checks,
                "diagnosis": diag.as_dict(),
            }
        )

        active_ledger.record_transition(
            state=WorkflowState.ANALYZE_CRATE,
            input_hash=crate_hash,
            verdict=eng_res.verdict.value,
            diagnosis_category=diag.category,
            next_action=diag.next_action,
            wall_ms=eng_res.wall_ms,
            detail={
                "round": round_idx,
                "score": list(score),
                "init_status": eng_res.init_status,
                "regressed_checks": cp_update.regressed_checks,
            },
            artifacts_update={"last_sync_ir": eng_res.artifact_path},
            last_diagnosis=diag.as_dict(),
            increment_stage="analyze",
        )

        if eng_res.verdict == Verdict.PASS and eng_res.complete:
            active_ledger.record_transition(
                state=WorkflowState.VERIFIED,
                input_hash=crate_hash,
                verdict=Verdict.PASS.value,
                diagnosis_category="none",
                next_action="none",
                detail={"round": round_idx, "init_status": eng_res.init_status},
            )
            return CodeFirstResult(
                status="verified",
                verdict=Verdict.PASS.value,
                complete=True,
                crate_dir=str(work_crate),
                run_dir=str(run_root),
                rounds=rounds_run,
                init_status=eng_res.init_status,
                engine_result=eng_res,
                diagnosis=diag,
                best_score=list(best_cp.best_score) if best_cp.best_score else None,
                ledger_path=str(active_ledger.ledger_path),
                state_path=str(active_ledger.state_path),
                history=history,
            )

        if patch_provider is None or round_idx >= max_iters:
            break

        # Request targeted patch guided by Diagnosis + regression diff
        p_status = budget.check_stage("patch")
        if not p_status.allowed:
            break

        fb_blocks = [diag.to_prompt_feedback(max_chars=3500)]
        if cp_update.regression_feedback:
            fb_blocks.append(cp_update.regression_feedback)
        if extra_feedback_notes:
            fb_blocks.extend(extra_feedback_notes[-2:])
        prompt_text = (
            "Repair the Rust crate below to satisfy all concurrency and domain invariants.\n\n"
            + "\n\n".join(fb_blocks)
            + "\n\n## Current Crate Sources\n"
            + _snapshot_crate_sources(work_crate)
            + '\n\nReturn JSON: {"files": {"src/main.rs": "<updated Rust source>"}}.'
        )

        t0 = time.monotonic()
        req = CandidateRequest(
            requirements=prompt_text,
            contract=baseline_contract or {},
            attempt=round_idx,
            feedback={"diagnosis": diag.as_dict(), "regression": cp_update.regression_feedback},
        )
        resp = patch_provider.propose(req)
        patch_wall_ms = resp.wall_ms or int((time.monotonic() - t0) * 1000)
        in_tok, out_tok = normalize_token_usage(resp.usage)
        patch_tokens = in_tok + out_tok
        budget.record("patch", wall_ms=patch_wall_ms, tokens=patch_tokens, had_error=bool(resp.error))

        files, contract_override = _parse_crate_patch(resp.text)
        if contract_override is not None and baseline_contract is not None:
            pres = RequirementPreservationGuard.check(baseline_contract, contract_override)
            if not pres.preserved:
                extra_feedback_notes.append(
                    "CONTRACT WEAKENING REJECTED: automatic repair may never drop or weaken "
                    f"protocol properties or domain_invariants ({'; '.join(pres.reasons)})."
                )
        written = _apply_crate_files(work_crate, files) if files else []
        active_ledger.record_transition(
            state=WorkflowState.PATCH,
            input_hash=canonical_crate_hash(work_crate),
            verdict=eng_res.verdict.value,
            diagnosis_category=diag.category,
            next_action="reverify" if written else "empty_patch",
            wall_ms=patch_wall_ms,
            tokens=patch_tokens,
            detail={"round": round_idx, "files_written": written, "error": resp.error},
            increment_stage="patch",
        )
        if not written:
            extra_feedback_notes.append("Previous patch reply contained no writable Rust source files.")

    final_verdict = last_res.verdict.value if last_res is not None else Verdict.UNKNOWN.value
    final_status = "failed" if final_verdict in (Verdict.FAIL.value, Verdict.INVALID.value) else "unknown"
    terminal_state = WorkflowState.FAILED if final_status == "failed" else WorkflowState.HALTED_UNKNOWN
    active_ledger.record_transition(
        state=terminal_state,
        input_hash=canonical_crate_hash(work_crate),
        verdict=final_verdict,
        diagnosis_category=last_diag.category if last_diag else "none",
        next_action=last_diag.next_action if last_diag else "none",
        detail={"rounds": rounds_run},
    )
    return CodeFirstResult(
        status=final_status,
        verdict=final_verdict,
        complete=bool(last_res.complete) if last_res is not None else False,
        crate_dir=str(work_crate),
        run_dir=str(run_root),
        rounds=rounds_run,
        init_status=last_res.init_status if last_res else None,
        engine_result=last_res,
        diagnosis=last_diag,
        best_score=list(best_cp.best_score) if best_cp.best_score else None,
        ledger_path=str(active_ledger.ledger_path),
        state_path=str(active_ledger.state_path),
        history=history,
        error=last_diag.summary if last_diag else None,
    )


def resume_code_first_workflow(
    run_dir: Path | str,
    *,
    engine: ConcVerifyEngine | None = None,
    patch_provider: CandidateProvider | None = None,
    solver: str | None = None,
    require_init: bool | None = None,
    max_rounds: int | None = None,
) -> CodeFirstResult:
    """Resume an interrupted Track A workflow from ``run_dir/state.json``."""
    ledger = RunLedger.load(run_dir)
    cp = ledger.checkpoint
    if cp.state == WorkflowState.VERIFIED.value:
        return CodeFirstResult(
            status="verified",
            verdict=Verdict.PASS.value,
            complete=True,
            crate_dir=str(cp.artifacts.get("work_crate_dir") or cp.config.get("crate_dir") or ""),
            run_dir=str(ledger.run_dir),
            rounds=cp.attempts.get("analyze", 0),
            best_score=cp.best_score,
            ledger_path=str(ledger.ledger_path),
            state_path=str(ledger.state_path),
        )
    crate = cp.artifacts.get("orig_crate_dir") or cp.artifacts.get("work_crate_dir") or cp.config.get("crate_dir")
    if not crate:
        raise ValueError(f"cannot resume code_first run in {ledger.run_dir}: missing crate_dir")
    eff_solver = solver if solver is not None else str(cp.config.get("solver") or "auto")
    eff_require_init = require_init if require_init is not None else bool(cp.config.get("require_init", False))
    eff_max_rounds = max_rounds if max_rounds is not None else int(cp.config.get("max_rounds", 4))
    cp.config["solver"] = eff_solver
    cp.config["require_init"] = eff_require_init
    cp.config["max_rounds"] = eff_max_rounds
    ledger.save_checkpoint()
    return run_code_first_workflow(
        crate,
        out_dir=ledger.run_dir,
        contract=cp.artifacts.get("contract_path"),
        codegen_map=cp.artifacts.get("codegen_map_path"),
        engine=engine,
        patch_provider=patch_provider,
        solver=eff_solver,
        require_init=eff_require_init,
        max_rounds=eff_max_rounds,
        in_place=bool(cp.config.get("in_place", False)),
        ledger=ledger,
    )


__all__ = [
    "CodeFirstResult",
    "resume_code_first_workflow",
    "run_code_first_workflow",
]
