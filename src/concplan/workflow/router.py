"""Structured failure triage and action routing for ConcVerify reports."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from ..code_verify.mir_refinement import attribute_rustc_errors_to_holes
from ..core.engine import EngineResult, Verdict

FAILURE_CATEGORIES = frozenset({
    "none",
    "schema_invalid",
    "compile_error",
    "lock_order_deadlock",
    "o1_purity",
    "o3_data_guard",
    "lock_across_await",
    "toctou_split",
    "domain_invariant_fail",
    "protocol_or_refinement_fail",
    "soundness_boundary_incomplete",
    "state_space_truncated",
    "solver_unavailable_or_timeout",
})

_RUSTC_ERR_RE = re.compile(r"(?m)^error(?:\[E\d+\])?:")


def _fmt_span(span: Any) -> str | None:
    if isinstance(span, str) and span.strip():
        return span.strip()
    if isinstance(span, dict):
        f = span.get("file")
        line = span.get("line")
        col = span.get("col")
        if f and line is not None:
            return f"{f}:{line}:{col}" if col is not None else f"{f}:{line}"
    return None


def _coerce_engine_result(result: EngineResult | dict[str, Any]) -> EngineResult:
    if isinstance(result, EngineResult):
        return result
    if isinstance(result, dict):
        cmd = str(result.get("command") or result.get("_command") or "unknown")
        exit_code = int(result.get("exit_code") or 0)
        wall_ms = int(result.get("wall_ms") or 0)
        stderr = str(result.get("stderr") or "")
        payload = result.get("payload") if isinstance(result.get("payload"), dict) else result
        return EngineResult.from_payload(
            command=cmd,
            payload=payload,
            exit_code=exit_code,
            wall_ms=wall_ms,
            stderr=stderr,
            artifact_path=result.get("artifact_path"),
            workdir=str(result.get("workdir") or ""),
            error=result.get("error"),
        )
    raise TypeError(f"expected EngineResult or dict, got {type(result).__name__}")


@dataclass
class Diagnosis:
    """Structured triage diagnosis and recommended next action."""

    category: str
    next_action: str
    verdict: str
    summary: str
    details: list[dict[str, Any]] = field(default_factory=list)
    offending_holes: list[str] = field(default_factory=list)
    spans: list[str] = field(default_factory=list)
    counterexamples: list[dict[str, Any]] = field(default_factory=list)
    suggested_solver: str | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "category": self.category,
            "next_action": self.next_action,
            "verdict": self.verdict,
            "summary": self.summary,
            "details": [dict(d) for d in self.details],
            "offending_holes": list(self.offending_holes),
            "spans": list(self.spans),
            "counterexamples": [dict(c) for c in self.counterexamples],
        }
        if self.suggested_solver is not None:
            out["suggested_solver"] = self.suggested_solver
        return out

    def to_prompt_feedback(self, max_chars: int = 4000) -> str:
        """Emit compact, high-signal repair guidance capped at ``max_chars``."""
        lines: list[str] = [
            f"### Verification Diagnosis: `{self.category}` -> action `{self.next_action}`",
            f"- Verdict: **{self.verdict}**",
            f"- Summary: {self.summary}",
        ]
        if self.offending_holes:
            lines.append(f"- Offending holes: `{', '.join(self.offending_holes)}`")
        if self.spans:
            lines.append(f"- Source spans: {', '.join(f'`{s}`' for s in self.spans[:12])}")
        if self.suggested_solver:
            lines.append(f"- Suggested fallback solver: `{self.suggested_solver}`")
        if self.counterexamples:
            lines.append("- Counterexamples:")
            for cx in self.counterexamples[:6]:
                inv_id = cx.get("id") or cx.get("property_id") or "?"
                fn = cx.get("function") or ""
                exit_kind = cx.get("exit") or ""
                model = cx.get("model")
                query = cx.get("query")
                span = cx.get("span")
                pre_summary = cx.get("pre_summary")
                post_summary = cx.get("post_summary")
                post_values = cx.get("post_values")
                source_line = cx.get("source_line")
                parts = [f"id=`{inv_id}`"]
                if fn:
                    parts.append(f"fn=`{fn}`")
                if exit_kind:
                    parts.append(f"exit=`{exit_kind}`")
                if span:
                    parts.append(f"span=`{span}`")
                if pre_summary:
                    parts.append(f"{pre_summary}")
                if post_summary:
                    parts.append(f"{post_summary}")
                if post_values:
                    parts.append(f"post_values={json.dumps(post_values, sort_keys=True, ensure_ascii=False)}")
                if source_line:
                    parts.append(f"code=`{source_line}`")
                if model:
                    parts.append(f"model={json.dumps(model, sort_keys=True, ensure_ascii=False)}")
                if query:
                    parts.append(f"smt2=`{query}`")
                lines.append(f"  - {', '.join(parts)}")
        timelines: list[dict[str, Any]] = []
        for item in self.details:
            tl = item.get("interleaving_timeline")
            if isinstance(tl, list) and tl:
                timelines.extend(step for step in tl if isinstance(step, dict))
                break
        if timelines:
            lines.append("- Interleaving Timeline:")
            for step in timelines[:16]:
                sno = step.get("step", "?")
                tid = step.get("thread", "?")
                rfn = step.get("role_fn") or ""
                sp = _fmt_span(step.get("span"))
                loc = f" @ {sp}" if sp else ""
                act = step.get("action") or ""
                holds = step.get("held_locks_after") or []
                code = step.get("source_line")
                tail = f" | `{code}`" if code else ""
                lines.append(f"  - Step {sno} [T{tid} {rfn}{loc}] {act} | holds=[{', '.join(holds)}]{tail}")
        if self.details:
            lines.append("- Actionable Findings:")
            for item in self.details[:10]:
                msg = item.get("message") or json.dumps(item, ensure_ascii=False)
                lines.append(f"  - {msg}")

        text = "\n".join(lines)
        if len(text) > max_chars:
            suffix = "\n... [truncated]"
            return text[: max(0, max_chars - len(suffix))] + suffix
        return text


def _is_deadlock_protocol_failure(result: EngineResult) -> bool:
    proto = result.protocol
    if proto is not None:
        for d in proto.diagnostics:
            cat = str(d.get("triage_category") or "").lower()
            kind = str(d.get("kind") or "").lower()
            msg = str(d.get("message") or "").lower()
            if (
                "deadlock" in cat
                or "lock_order" in cat
                or "abba" in cat
                or kind in ("deadlock", "partial_deadlock", "lock_order_cycle")
                or "deadlock" in msg
                or "lock cycle" in msg
            ):
                return True
        for p in proto.properties:
            if str(p.get("outcome") or "").upper() == "FAIL":
                pk = str(p.get("kind") or "").lower()
                if pk == "deadlock_free":
                    return True
    payload = result.payload
    if payload.get("cross_module_lock_cycle") is True:
        return True
    summary = payload.get("summary")
    if isinstance(summary, dict) and summary.get("cross_module_lock_cycle") is True:
        return True
    return False


class DiagnosticRouter:
    """Classify any ConcVerify result into one of the 12 structured failure classes."""

    @classmethod
    def classify(
        cls,
        result: EngineResult | dict[str, Any],
        *,
        rustc_output: str = "",
        hole_context: dict[str, Any] | None = None,
        bounds_increased: bool = False,
        current_solver: str = "auto",
    ) -> Diagnosis:
        res = _coerce_engine_result(result)
        payload = res.payload
        ctx = hole_context or {}

        # 0. Clean PASS
        if res.verdict == Verdict.PASS and res.complete and not rustc_output.strip():
            return Diagnosis(
                category="none",
                next_action="none",
                verdict=Verdict.PASS.value,
                summary=f"{res.command} passed completely.",
            )

        # 1. Compile error (explicit rustc output or stderr containing rustc errors)
        combined_rustc = (rustc_output or "").strip()
        if not combined_rustc and res.verdict in (Verdict.ERROR, Verdict.FAIL):
            err_text = f"{res.stderr}\n{res.error or ''}\n{payload.get('reason') or ''}"
            if _RUSTC_ERR_RE.search(err_text) or "could not compile" in err_text:
                combined_rustc = err_text.strip()
        if combined_rustc and (_RUSTC_ERR_RE.search(combined_rustc) or "could not compile" in combined_rustc or bool(rustc_output.strip())):
            hole_ranges = dict(ctx.get("hole_ranges") or {})
            hole_meta = dict(ctx.get("hole_meta") or {})
            fn_hole_ranges = dict(ctx.get("fn_hole_ranges") or {})
            fn_hole_meta = dict(ctx.get("fn_hole_meta") or {})
            type_hole_ranges = dict(ctx.get("type_hole_ranges") or {})
            type_hole_meta = dict(ctx.get("type_hole_meta") or {})
            attributed = attribute_rustc_errors_to_holes(
                combined_rustc,
                plugin_name="rustc",
                hole_ranges=hole_ranges,
                hole_meta=hole_meta,
                fn_hole_ranges=fn_hole_ranges,
                fn_hole_meta=fn_hole_meta,
                type_hole_ranges=type_hole_ranges,
                type_hole_meta=type_hole_meta,
            )
            holes = list(dict.fromkeys(v.hole_id for v in attributed if v.hole_id))
            spans = list(dict.fromkeys(v.rust_span for v in attributed if v.rust_span))
            details = [v.as_dict() for v in attributed] or [
                {"kind": "compile_error", "message": combined_rustc[-1500:]}
            ]
            return Diagnosis(
                category="compile_error",
                next_action="local_code_patch",
                verdict=res.verdict.value,
                summary=(
                    f"Rust compilation failed ({len(details)} diagnostic(s))"
                    + (f" affecting holes {holes}" if holes else "")
                ),
                details=details,
                offending_holes=holes,
                spans=spans,
            )

        # 2. Schema invalid / contract validation failure
        validation = payload.get("validation") if isinstance(payload.get("validation"), dict) else None
        if res.verdict == Verdict.INVALID or (
            res.command == "validate-contract" and res.verdict != Verdict.PASS
        ) or (validation is not None and validation.get("ok") is False):
            issues: list[dict[str, Any]] = []
            if validation and isinstance(validation.get("issues"), list):
                issues = [dict(i) for i in validation["issues"] if isinstance(i, dict)]
            elif isinstance(payload.get("issues"), list):
                issues = [dict(i) for i in payload["issues"] if isinstance(i, dict)]
            elif validation and isinstance(validation.get("diagnostics"), list):
                issues = [dict(i) for i in validation["diagnostics"] if isinstance(i, dict)]
            elif isinstance(payload.get("diagnostics"), list):
                issues = [dict(i) for i in payload["diagnostics"] if isinstance(i, dict)]
            elif res.reason or res.error or payload.get("error"):
                issues = [{"message": str(res.reason or res.error or payload.get("error"))}]
            return Diagnosis(
                category="schema_invalid",
                next_action="local_schema_fix",
                verdict=res.verdict.value,
                summary=f"Schema or contract validation failed ({len(issues)} issue(s)).",
                details=issues,
            )

        # 3. MIR static facts checks (O1 purity, lock-across-await, TOCTOU, O3 guards, unresolved anchor)
        facts = res.facts
        if facts is not None:
            if facts.impure_holes:
                holes = list(dict.fromkeys(str(p.get("hole_id") or "") for p in facts.impure_holes if p.get("hole_id")))
                spans = list(dict.fromkeys(s for s in (_fmt_span(p.get("span")) for p in facts.impure_holes) if s))
                details = [
                    {
                        "hole_id": p.get("hole_id"),
                        "chain": p.get("chain") or [],
                        "span": _fmt_span(p.get("span")),
                        "message": (
                            f"O1 purity violation in hole '{p.get('hole_id')}': "
                            f"call/sync chain {p.get('chain') or []} at {_fmt_span(p.get('span')) or 'unknown'}"
                        ),
                    }
                    for p in facts.impure_holes
                ]
                return Diagnosis(
                    category="o1_purity",
                    next_action="local_hole_patch",
                    verdict=res.verdict.value,
                    summary=f"O1 hole purity violation in {len(facts.impure_holes)} hole(s): {', '.join(holes) or 'unknown'}.",
                    details=details,
                    offending_holes=holes,
                    spans=spans,
                )

            if facts.lock_across_await:
                spans = list(dict.fromkeys(s for s in (_fmt_span(x.get("yield_span")) for x in facts.lock_across_await) if s))
                details = [
                    {
                        "fn_name": x.get("fn_name"),
                        "yield_span": _fmt_span(x.get("yield_span")),
                        "held_guard_type": x.get("held_guard_type"),
                        "resource": x.get("resource"),
                        "message": (
                            f"Lock guard '{x.get('held_guard_type')}' held across `.await` in "
                            f"`{x.get('fn_name')}` at {_fmt_span(x.get('yield_span')) or 'unknown'}; "
                            "drop the guard before awaiting."
                        ),
                    }
                    for x in facts.lock_across_await
                ]
                return Diagnosis(
                    category="lock_across_await",
                    next_action="local_code_patch",
                    verdict=res.verdict.value,
                    summary=f"Lock guard held across `.await` in {len(facts.lock_across_await)} suspension point(s).",
                    details=details,
                    spans=spans,
                )

            if facts.toctou_splits:
                spans: list[str] = []
                details = []
                for sp in facts.toctou_splits:
                    r_span = _fmt_span(sp.get("read_span"))
                    d_span = _fmt_span(sp.get("drop_span"))
                    a_span = _fmt_span(sp.get("reacquire_span"))
                    w_span = _fmt_span(sp.get("write_span"))
                    for s in (r_span, d_span, a_span, w_span):
                        if s and s not in spans:
                            spans.append(s)
                    details.append(
                        {
                            "fn_name": sp.get("fn_name"),
                            "resource": sp.get("resource"),
                            "carried_var": sp.get("carried_var"),
                            "read_span": r_span,
                            "drop_span": d_span,
                            "reacquire_span": a_span,
                            "write_span": w_span,
                            "message": (
                                f"TOCTOU lock split in `{sp.get('fn_name')}` on `{sp.get('resource')}` "
                                f"(carried_var=`{sp.get('carried_var')}`): read={r_span}, drop={d_span}, "
                                f"reacquire={a_span}, write={w_span}. Combine read-check-write under one lock guard."
                            ),
                        }
                    )
                return Diagnosis(
                    category="toctou_split",
                    next_action="local_code_patch",
                    verdict=res.verdict.value,
                    summary=f"TOCTOU lock-split detected in {len(facts.toctou_splits)} site(s).",
                    details=details,
                    spans=spans,
                )

            if facts.unguarded_accesses:
                spans = list(dict.fromkeys(s for s in (_fmt_span(g.get("span")) for g in facts.unguarded_accesses) if s))
                details = [
                    {
                        "field": g.get("field"),
                        "access_kind": g.get("access_kind"),
                        "required_lock": g.get("required_lock"),
                        "definitely_held_locks": g.get("definitely_held_locks") or [],
                        "span": _fmt_span(g.get("span")),
                        "message": (
                            f"O3 data-guard violation: {g.get('access_kind')} of field `{g.get('field')}` "
                            f"at {_fmt_span(g.get('span')) or 'unknown'} requires lock `{g.get('required_lock')}` "
                            f"(held={g.get('definitely_held_locks') or []})."
                        ),
                    }
                    for g in facts.unguarded_accesses
                ]
                return Diagnosis(
                    category="o3_data_guard",
                    next_action="local_code_patch",
                    verdict=res.verdict.value,
                    summary=f"O3 unguarded shared-data access in {len(facts.unguarded_accesses)} site(s).",
                    details=details,
                    spans=spans,
                )

            if facts.unresolved_anchor_ops:
                holes: list[str] = []
                spans = []
                details = []
                for u in facts.unresolved_anchor_ops:
                    reason_str = str(u.get("reason") or "")
                    hid = reason_str.split(":", 1)[1].strip().strip('"') if ":" in reason_str else ""
                    if hid and hid not in holes:
                        holes.append(hid)
                    sp_str = _fmt_span(u.get("span"))
                    if sp_str and sp_str not in spans:
                        spans.append(sp_str)
                    details.append(
                        {
                            "kind": "missing_anchor_protocol",
                            "hole_id": hid or None,
                            "span": sp_str,
                            "message": (
                                f"Anchor hole `{hid or 'unknown'}` at {sp_str or 'unknown'} omitted "
                                "required synchronization operations declared in its protocol steps."
                            ),
                        }
                    )
                return Diagnosis(
                    category="protocol_or_refinement_fail",
                    next_action="local_hole_patch",
                    verdict=res.verdict.value,
                    summary=f"Missing anchor protocol steps in hole(s): {', '.join(holes) or 'unknown'}.",
                    details=details,
                    offending_holes=holes,
                    spans=spans,
                )

        # 4. Domain invariant SMT FAIL rows (Normal, EarlyReturnErr, DropExit, UnwindExit, Init)
        domain_fails = [r for r in res.domain if r.verdict == "FAIL"]
        if domain_fails:
            spans = list(dict.fromkeys(s for s in (_fmt_span(r.span) for r in domain_fails) if s))
            counterexamples = []
            details = []
            for row in domain_fails:
                sp_str = _fmt_span(row.span)
                exit_k = row.exit or "Normal"
                raw_cx = row.counterexample if isinstance(row.counterexample, dict) else {}
                cx: dict[str, Any] = {
                    "id": row.id,
                    "function": row.function,
                    "exit": exit_k,
                    "span": sp_str,
                    "model": dict(row.model),
                    "query": row.query,
                }
                for key in ("pre_values", "post_values", "pre_summary", "post_summary", "source_line"):
                    if raw_cx.get(key) is not None:
                        cx[key] = raw_cx[key]
                counterexamples.append(cx)
                hint = ""
                if exit_k == "UnwindExit":
                    hint = " Use checked/saturating arithmetic or guard bounds before mutating fields so panics cannot leave partial updates."
                elif exit_k == "Init":
                    hint = " Fix the Mutex::new/RwLock::new initial field values to satisfy the invariant at construction."
                elif exit_k == "EarlyReturnErr":
                    hint = " Validate fallible operations (`?`/early Err return) BEFORE mutating guarded state."
                elif exit_k == "DropExit":
                    hint = " Restore the invariant before explicitly dropping the lock guard."
                trace_bits = []
                if cx.get("pre_summary"):
                    trace_bits.append(str(cx["pre_summary"]))
                if cx.get("post_summary"):
                    trace_bits.append(str(cx["post_summary"]))
                if cx.get("source_line"):
                    trace_bits.append(f"code=`{cx['source_line']}`")
                trace_msg = ("; " + "; ".join(trace_bits)) if trace_bits else ""
                details.append(
                    {
                        **cx,
                        "message": (
                            f"Domain invariant `{row.id}` FAILED in `{row.function}` on exit `{exit_k}`"
                            + (f" at {sp_str}" if sp_str else "")
                            + trace_msg
                            + f" with counterexample model={json.dumps(row.model, sort_keys=True)}"
                            + (f" (query: {row.query})" if row.query else "")
                            + f".{hint}"
                        ),
                    }
                )
            return Diagnosis(
                category="domain_invariant_fail",
                next_action="local_code_patch",
                verdict=res.verdict.value,
                summary=f"{len(domain_fails)} domain invariant check(s) failed ({', '.join(sorted({r.exit or 'Normal' for r in domain_fails}))}).",
                details=details,
                spans=spans,
                counterexamples=counterexamples,
            )

        # 5. Lock-order deadlock vs other protocol/refinement FAIL
        if res.verdict == Verdict.FAIL:
            if _is_deadlock_protocol_failure(res):
                diags = [dict(d) for d in (res.protocol.diagnostics if res.protocol else ())]
                spans = []
                for d in diags:
                    for step in d.get("interleaving_timeline") or []:
                        if isinstance(step, dict):
                            sp = _fmt_span(step.get("span"))
                            if sp and sp not in spans:
                                spans.append(sp)
                return Diagnosis(
                    category="lock_order_deadlock",
                    next_action="deterministic_repair",
                    verdict=res.verdict.value,
                    summary="Lock-order deadlock / cycle detected; run deterministic zero-token `concverify repair` first.",
                    details=diags or [{"message": "deadlock or lock-order cycle detected"}],
                    spans=spans,
                )
            details = []
            spans = []
            if res.simulation is not None and not res.simulation.ok:
                details.append(
                    {
                        "kind": "stuttering_refinement_fail",
                        "simulated": res.simulation.simulated,
                        "lock_divergences": list(res.simulation.lock_divergences),
                        "deadlocked_impl_states": list(res.simulation.deadlocked_impl_states),
                        "message": (
                            f"Implementation failed stuttering refinement: simulated={res.simulation.simulated}, "
                            f"lock_divergences={len(res.simulation.lock_divergences)}, "
                            f"deadlocked_impl_states={len(res.simulation.deadlocked_impl_states)}."
                        ),
                    }
                )
            if res.protocol is not None:
                for d in res.protocol.diagnostics:
                    dd = dict(d)
                    for step in dd.get("interleaving_timeline") or []:
                        if isinstance(step, dict):
                            sp = _fmt_span(step.get("span"))
                            if sp and sp not in spans:
                                spans.append(sp)
                    details.append(dd)
            next_act = (
                "escalate_to_plan"
                if res.command in ("verify-refinement", "analyze-crate")
                else "protocol_redesign"
            )
            return Diagnosis(
                category="protocol_or_refinement_fail",
                next_action=next_act,
                verdict=res.verdict.value,
                summary=f"Protocol or stuttering refinement check failed during `{res.command}`.",
                details=details or [{"message": res.reason or "protocol or refinement check failed"}],
                spans=spans,
            )

        # 6. Solver unavailable or timeout
        solver_rows = [
            r
            for r in res.domain
            if r.reason in ("solver_unavailable", "solver_timeout", "solver_unknown", "solver_io")
        ]
        if solver_rows:
            next_solver = "cvc5" if current_solver in ("auto", "z3") else None
            details = [
                {
                    "id": r.id,
                    "function": r.function,
                    "reason": r.reason,
                    "query": r.query,
                    "message": f"SMT solver failure (`{r.reason}`) for invariant `{r.id}` in `{r.function}`.",
                }
                for r in solver_rows
            ]
            return Diagnosis(
                category="solver_unavailable_or_timeout",
                next_action="fallback_solver_or_halt",
                verdict=res.verdict.value,
                summary=f"SMT solver failed ({', '.join(sorted({r.reason for r in solver_rows}))}); "
                + (f"retry with `{next_solver}` or halt as UNKNOWN." if next_solver else "halt as UNKNOWN."),
                details=details,
                suggested_solver=next_solver,
            )

        # 7. State space truncated / incomplete refinement graph
        proto_truncated = bool(
            res.protocol is not None
            and (res.protocol.truncated or res.protocol.frontier_state_count > 0)
        )
        if proto_truncated or res.reason in ("refinement_graph_incomplete", "protocol_incomplete"):
            action = "halt_unresolved" if bounds_increased else "increase_bounds_once"
            frontier = res.protocol.frontier_state_count if res.protocol else 0
            states = res.protocol.states_explored if res.protocol else None
            return Diagnosis(
                category="state_space_truncated",
                next_action=action,
                verdict=res.verdict.value,
                summary=(
                    f"State-space exploration truncated (states={states}, frontier={frontier}, reason={res.reason}). "
                    "Never weaken the contract; increase search bounds once or halt as UNKNOWN."
                ),
                details=[
                    {
                        "states_explored": states,
                        "frontier_state_count": frontier,
                        "reason": res.reason,
                        "message": f"Exploration incomplete (action={action}).",
                    }
                ],
            )

        # 8. Soundness boundary incomplete or incomplete domain/init evidence
        sb = facts.soundness_boundary if facts is not None else None
        domain_unknowns = [r for r in res.domain if not r.complete or r.verdict == "UNKNOWN"]
        if (sb is not None and not sb.complete) or domain_unknowns or not res.complete or res.verdict == Verdict.UNKNOWN:
            details = []
            spans = []
            if sb is not None and not sb.complete:
                if not sb.unsafe_free:
                    details.append({"flag": "unsafe_free", "message": "Unsafe code or raw pointer detected (`unsafe_free=false`); refactor to Safe Rust."})
                if not sb.alias_complete:
                    details.append({"flag": "alias_complete", "message": "Dynamic/aliased lock or trait object prevented sound alias analysis (`alias_complete=false`)."})
                if not sb.color_complete:
                    details.append({"flag": "color_complete", "message": "Unresolved thread/entry coloring (`color_complete=false`); ensure direct `std::thread::spawn` and `main` entry."})
                for op in sb.unmodeled_ops:
                    sp = _fmt_span(op.get("span"))
                    if sp and sp not in spans:
                        spans.append(sp)
                    details.append(
                        {
                            "reason": op.get("reason"),
                            "span": sp,
                            "message": f"Unmodeled operation `{op.get('reason')}`" + (f" at {sp}" if sp else ""),
                        }
                    )
            for row in domain_unknowns:
                sp = _fmt_span(row.span)
                if sp and sp not in spans:
                    spans.append(sp)
                details.append(
                    {
                        "id": row.id,
                        "function": row.function,
                        "exit": row.exit,
                        "reason": row.reason,
                        "span": sp,
                        "message": f"Incomplete domain check for `{row.id}` (exit={row.exit}, reason=`{row.reason}`).",
                    }
                )
            if not details:
                details.append({"reason": res.reason or res.error or "incomplete_evidence", "message": str(res.reason or res.error or "soundness boundary incomplete")})
            return Diagnosis(
                category="soundness_boundary_incomplete",
                next_action="boundary_refactor",
                verdict=res.verdict.value,
                summary="Soundness boundary or verification evidence is incomplete; refactor unsupported constructs (never downgrade to PASS).",
                details=details,
                spans=spans,
            )

        # Fallback
        return Diagnosis(
            category="schema_invalid" if res.verdict == Verdict.UNSUPPORTED else "soundness_boundary_incomplete",
            next_action="local_schema_fix" if res.verdict == Verdict.UNSUPPORTED else "boundary_refactor",
            verdict=res.verdict.value,
            summary=res.error or res.reason or f"Command `{res.command}` returned {res.verdict.value}.",
            details=[{"reason": res.reason, "error": res.error, "message": str(res.error or res.reason or res.verdict.value)}],
        )


__all__ = ["Diagnosis", "DiagnosticRouter", "FAILURE_CATEGORIES"]
