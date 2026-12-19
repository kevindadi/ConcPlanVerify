"""Generator-isolated frozen evaluator (Section 5)."""

from __future__ import annotations

import copy
import hashlib
import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.concir_client import ConcirClient
from ..planning.models import _canonical_json_hash

EVALUATOR_VERSION = "concplan-frozen-evaluator/r4"


class _FrozenDict(dict):
    """Recursively immutable dict view that rejects in-place mutation while remaining JSON-serializable."""

    def _readonly(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("FrozenEvaluationSpec data is immutable; construct a new FrozenEvaluationSpec version instead")

    __setitem__ = _readonly
    __delitem__ = _readonly
    clear = _readonly
    pop = _readonly
    popitem = _readonly
    setdefault = _readonly
    update = _readonly
    __ior__ = _readonly

    def copy(self) -> dict[Any, Any]:
        return _thaw(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> dict[Any, Any]:
        return {copy.deepcopy(k, memo): copy.deepcopy(v, memo) for k, v in self.items()}


class _FrozenList(list):
    """Recursively immutable list view that rejects in-place mutation while remaining JSON-serializable."""

    def _readonly(self, *args: Any, **kwargs: Any) -> Any:
        raise TypeError("FrozenEvaluationSpec data is immutable; construct a new FrozenEvaluationSpec version instead")

    __setitem__ = _readonly
    __delitem__ = _readonly
    append = _readonly
    clear = _readonly
    extend = _readonly
    insert = _readonly
    pop = _readonly
    remove = _readonly
    reverse = _readonly
    sort = _readonly
    __iadd__ = _readonly
    __imul__ = _readonly

    def copy(self) -> list[Any]:
        return _thaw(self)

    def __deepcopy__(self, memo: dict[int, Any]) -> list[Any]:
        return [copy.deepcopy(x, memo) for x in self]


def _deep_freeze(value: Any) -> Any:
    if isinstance(value, dict):
        return _FrozenDict({k: _deep_freeze(v) for k, v in value.items()})
    if isinstance(value, list):
        return _FrozenList(_deep_freeze(x) for x in value)
    if isinstance(value, tuple):
        return tuple(_deep_freeze(x) for x in value)
    return value


def _thaw(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_thaw(x) for x in value]
    if isinstance(value, tuple):
        return [_thaw(x) for x in value]
    return value


@dataclass(frozen=True)
class GeneratorTaskInput:
    """Strictly what the generator/agent sees — NO frozen contract or reference CIR."""

    task_id: str
    requirements_text: str
    budget_cap: dict[str, Any]
    allowed_feedback_channels: list[str]
    tool_version: str
    prompt_transform_version: str
    requirements_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.requirements_sha256:
            object.__setattr__(
                self,
                "requirements_sha256",
                hashlib.sha256(self.requirements_text.encode("utf-8")).hexdigest(),
            )

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "requirements_text": self.requirements_text,
            "requirements_sha256": self.requirements_sha256,
            "budget_cap": dict(self.budget_cap),
            "allowed_feedback_channels": list(self.allowed_feedback_channels),
            "tool_version": self.tool_version,
            "prompt_transform_version": self.prompt_transform_version,
        }


@dataclass(frozen=True)
class FrozenEvaluationSpec:
    """Evaluator-only truth bundle (frozen contract, optional reference CIR, budget/stopping rules)."""

    task_id: str
    frozen_contract: dict[str, Any]
    evaluator_version: str = EVALUATOR_VERSION
    reference_cir: dict[str, Any] | None = None
    requirements_clauses: dict[str, str] = field(default_factory=dict)
    contract_sha256: str = ""
    eval_spec_sha256: str = ""

    def __post_init__(self) -> None:
        frozen_contract = _deep_freeze(self.frozen_contract)
        frozen_clauses = _deep_freeze(dict(self.requirements_clauses))
        frozen_ref = _deep_freeze(self.reference_cir) if self.reference_cir is not None else None
        object.__setattr__(self, "frozen_contract", frozen_contract)
        object.__setattr__(self, "requirements_clauses", frozen_clauses)
        object.__setattr__(self, "reference_cir", frozen_ref)

        expected_csha = _canonical_json_hash(_thaw(frozen_contract))
        expected_esha = _canonical_json_hash(
            {
                "task_id": self.task_id,
                "evaluator_version": self.evaluator_version,
                "requirements_clauses": _thaw(frozen_clauses),
                "frozen_contract": _thaw(frozen_contract),
                "reference_cir": _thaw(frozen_ref),
            }
        )
        if self.contract_sha256 and self.contract_sha256 != expected_csha:
            raise ValueError(
                f"FrozenEvaluationSpec contract_sha256 mismatch: supplied={self.contract_sha256!r} != computed={expected_csha!r}"
            )
        if self.eval_spec_sha256 and self.eval_spec_sha256 != expected_esha:
            raise ValueError(
                f"FrozenEvaluationSpec eval_spec_sha256 mismatch: supplied={self.eval_spec_sha256!r} != computed={expected_esha!r}"
            )
        object.__setattr__(self, "contract_sha256", expected_csha)
        object.__setattr__(self, "eval_spec_sha256", expected_esha)

    def verify_integrity(self) -> dict[str, list[str]]:
        """Recompute digests (guarding against low-level mutation bypasses) and strictly validate clause mapping."""
        expected_csha = _canonical_json_hash(_thaw(self.frozen_contract))
        if self.contract_sha256 != expected_csha:
            raise ValueError(
                f"FrozenEvaluationSpec integrity failure: contract_sha256={self.contract_sha256!r} != recomputed={expected_csha!r}"
            )
        expected_esha = _canonical_json_hash(
            {
                "task_id": self.task_id,
                "evaluator_version": self.evaluator_version,
                "requirements_clauses": _thaw(self.requirements_clauses),
                "frozen_contract": _thaw(self.frozen_contract),
                "reference_cir": _thaw(self.reference_cir),
            }
        )
        if self.eval_spec_sha256 != expected_esha:
            raise ValueError(
                f"FrozenEvaluationSpec integrity failure: eval_spec_sha256={self.eval_spec_sha256!r} != recomputed={expected_esha!r}"
            )
        return build_clause_predicate_map(self, strict=True)


def build_clause_predicate_map_with_meta(
    eval_spec: FrozenEvaluationSpec,
    *,
    strict: bool = True,
) -> tuple[dict[str, list[str]], list[str]]:
    """Build complete pre-backend clause_id -> [predicate_id, ...] map and list any legacy id-fallback bindings.

    Explicit ``req`` arrays take strict precedence over property/preserved IDs:
    a predicate whose ID happens to match another clause name is NEVER auto-bound
    to that clause when it carries an explicit non-empty ``req``.
    """
    clauses = list(eval_spec.requirements_clauses.keys())
    clause_set = set(clauses)
    contract = eval_spec.frozen_contract or {}

    seen_pids: set[str] = set()
    all_pids: set[str] = set()
    raw_bindings: list[tuple[str, list[str]]] = []
    legacy_fallbacks: list[str] = []

    for prop in contract.get("properties") or []:
        if not isinstance(prop, dict):
            continue
        pid = str(prop.get("id") or "").strip()
        if not pid:
            if strict:
                raise ValueError("frozen_contract property missing non-empty 'id'")
            continue
        if strict and pid in seen_pids:
            raise ValueError(f"duplicate predicate id in frozen_contract properties: {pid!r}")
        seen_pids.add(pid)
        all_pids.add(pid)
        reqs = [str(r).strip() for r in (prop.get("req") or []) if str(r).strip()]
        if not reqs and pid in clause_set:
            reqs = [pid]
            legacy_fallbacks.append(pid)
        raw_bindings.append((pid, reqs))

    for pres in contract.get("preserved") or []:
        if not isinstance(pres, dict):
            continue
        pid = str(pres.get("id") or pres.get("description") or "").strip()
        if not pid:
            continue
        if pid in seen_pids and strict:
            raise ValueError(f"duplicate predicate id in frozen_contract preserved: {pid!r}")
        seen_pids.add(pid)
        all_pids.add(pid)
        reqs = [str(r).strip() for r in (pres.get("req") or []) if str(r).strip()]
        if not reqs and pid in clause_set:
            reqs = [pid]
            legacy_fallbacks.append(pid)
        raw_bindings.append((pid, reqs))

    clause_to_preds: dict[str, list[str]] = {cid: [] for cid in clauses}
    for pid, reqs in raw_bindings:
        for cid in reqs:
            if cid in clause_to_preds:
                if pid not in clause_to_preds[cid]:
                    clause_to_preds[cid].append(pid)
            elif strict and clause_set:
                raise ValueError(f"predicate {pid!r} references unknown clause {cid!r}")

    if strict:
        for cid, plist in clause_to_preds.items():
            for pid in plist:
                if pid not in all_pids:
                    raise ValueError(f"dangling predicate {pid!r} mapped for clause {cid!r}")

    return clause_to_preds, legacy_fallbacks


def build_clause_predicate_map(
    eval_spec: FrozenEvaluationSpec,
    *,
    strict: bool = True,
) -> dict[str, list[str]]:
    """Build complete pre-backend clause_id -> [predicate_id, ...] map from FrozenEvaluationSpec."""
    cmap, _ = build_clause_predicate_map_with_meta(eval_spec, strict=strict)
    return cmap


def assert_generator_isolation(
    gen_input: GeneratorTaskInput | dict[str, Any],
    eval_spec: FrozenEvaluationSpec,
) -> None:
    """Refuse evaluation runs where generator input leaks frozen contract or reference CIR."""
    if isinstance(gen_input, GeneratorTaskInput):
        raw = gen_input.as_dict()
        req_text = gen_input.requirements_text
    else:
        raw = dict(gen_input)
        req_text = str(raw.get("requirements_text") or "")

    forbidden_keys = ("frozen_contract", "reference_cir", "ground_truth", "eval_contract")
    for k in forbidden_keys:
        if k in raw and raw[k] is not None:
            raise ValueError(f"generator isolation violation: field {k!r} leaked into GeneratorTaskInput")

    # Detect verbatim embedding of the frozen contract / reference CIR JSON inside the prompt text.
    if len(req_text) >= 40:
        contract_compact = json.dumps(eval_spec.frozen_contract, sort_keys=True, separators=(",", ":"))
        if len(contract_compact) > 32 and contract_compact in req_text.replace(" ", ""):
            raise ValueError("generator isolation violation: frozen_contract JSON embedded in requirements_text")
        if eval_spec.reference_cir is not None:
            ref_compact = json.dumps(eval_spec.reference_cir, sort_keys=True, separators=(",", ":"))
            if len(ref_compact) > 32 and ref_compact in req_text.replace(" ", ""):
                raise ValueError("generator isolation violation: reference_cir JSON embedded in requirements_text")


class FrozenEvaluator:
    """Shared versioned evaluator applied uniformly across all arms (Section 5)."""

    def __init__(self, *, evaluator_version: str = EVALUATOR_VERSION) -> None:
        self.evaluator_version = evaluator_version

    @staticmethod
    def compute_clause_scores(
        *,
        clauses: list[str] | dict[str, Any],
        clause_to_predicates: dict[str, list[str]],
        predicate_outcomes: dict[str, str],
        clause_status_overrides: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Compute clause-level Requirement Coverage (RC) and Requirement Fidelity (RF)."""
        clause_ids = list(clauses.keys()) if isinstance(clauses, dict) else [str(c) for c in clauses]
        if not clause_ids:
            return {
                "total_clauses": 0,
                "rc": None,
                "rf": None,
                "clause_statuses": {},
                "counts": {},
            }

        def _norm_outcome(raw: Any) -> str:
            s = str(raw or "unknown").strip().lower()
            if s in {"pass", "valid", "ok", "true", "conformant"}:
                return "pass"
            if s in {"fail", "violation", "false"}:
                return "fail"
            if s in {"unwitnessed_bounded", "bounded_unwitnessed"}:
                return "unwitnessed_bounded"
            if s in {"truncated", "bounded_truncated"}:
                return "truncated"
            if s in {"unsupported", "model_only"}:
                return "unsupported"
            if s in {"unmapped", "missing"}:
                return "unmapped"
            if s in {"compile_error", "fail_compile"}:
                return "compile_error"
            if s in {"error", "tool_error", "protocol_error", "invalid", "extract_error"}:
                return "error"
            return "unknown"

        overrides = {str(k): str(v).strip().lower() for k, v in (clause_status_overrides or {}).items()}
        clause_statuses: dict[str, str] = {}
        counts: dict[str, int] = {}
        covered = 0
        fidelity_passed = 0

        for cid in clause_ids:
            if cid in overrides:
                st = overrides[cid]
                clause_statuses[cid] = st
                counts[st] = counts.get(st, 0) + 1
                if st in {"pass", "fail", "unwitnessed_bounded"}:
                    covered += 1
                if st == "pass":
                    fidelity_passed += 1
                continue

            preds = [str(p) for p in (clause_to_predicates.get(cid) or [])]
            if not preds:
                st = "unmapped"
                clause_statuses[cid] = st
                counts[st] = counts.get(st, 0) + 1
                continue

            outs = [_norm_outcome(predicate_outcomes.get(pid, "unknown")) for pid in preds]
            if "unmapped" in outs:
                st = "unmapped"
            elif all(o == "pass" for o in outs):
                st = "pass"
                covered += 1
                fidelity_passed += 1
            elif "fail" in outs:
                st = "fail"
                if all(o in {"pass", "fail", "unwitnessed_bounded"} for o in outs):
                    covered += 1
            elif "compile_error" in outs:
                st = "compile_error"
            elif "error" in outs:
                st = "error"
            elif "unsupported" in outs:
                st = "unsupported"
            elif "truncated" in outs:
                st = "truncated"
            elif "unwitnessed_bounded" in outs and all(o in {"pass", "unwitnessed_bounded"} for o in outs):
                st = "unwitnessed_bounded"
                covered += 1
            else:
                st = "unknown"

            clause_statuses[cid] = st
            counts[st] = counts.get(st, 0) + 1

        total = len(clause_ids)
        return {
            "total_clauses": total,
            "covered_clauses": covered,
            "satisfied_clauses": fidelity_passed,
            "rc": round(covered / total, 4),
            "rf": round(fidelity_passed / total, 4),
            "clause_statuses": clause_statuses,
            "counts": counts,
        }

    def evaluate_cir_candidate(
        self,
        *,
        arm_id: str,
        model_id: str,
        gen_input: GeneratorTaskInput,
        eval_spec: FrozenEvaluationSpec,
        candidate_cir: dict[str, Any] | None,
        method_accepted: bool,
        actual_consumption: dict[str, Any] | None = None,
        client: ConcirClient | None = None,
        data_source_kind: str = "offline_scripted_fixture",
        tool_version: str = "v8-r1",
    ) -> dict[str, Any]:
        assert_generator_isolation(gen_input, eval_spec)
        if eval_spec.task_id != gen_input.task_id:
            raise ValueError(f"task mismatch: {gen_input.task_id!r} != {eval_spec.task_id!r}")
        # Verify frozen spec integrity & unique predicate IDs strictly BEFORE candidate scoring.
        clause_to_preds = eval_spec.verify_integrity()
        _, legacy_id_fallbacks = build_clause_predicate_map_with_meta(eval_spec, strict=True)
        clauses_meta = list(eval_spec.requirements_clauses.keys())

        base = {
            "task_id": eval_spec.task_id,
            "arm_id": arm_id,
            "model_id": model_id,
            "data_source_kind": data_source_kind,
            "tool_version": tool_version,
            "evaluator_version": self.evaluator_version,
            "contract_sha256": eval_spec.contract_sha256,
            "eval_spec_sha256": eval_spec.eval_spec_sha256,
            "budget_cap": dict(gen_input.budget_cap),
            "actual_consumption": dict(actual_consumption or {}),
            "method_accepted": bool(method_accepted),
            "emitted_candidate": candidate_cir is not None,
            "legacy_id_fallbacks": legacy_id_fallbacks,
        }

        if candidate_cir is None:
            return {
                **base,
                "evaluator_status": "no_candidate",
                "failure_category": "no_candidate",
                "evaluable": False,
                "requirement_coverage": None,
                "rf_all_contribution": 0.0,
                "delivery_lower_bound": 0.0,
                "candidate_clause_rc": None,
                "candidate_clause_rf": None,
                "clause_rc": None,
                "clause_rf": None,
                "clause_scores": {
                    "total_clauses": len(clauses_meta),
                    "covered_clauses": 0,
                    "satisfied_clauses": 0,
                    "rc": None,
                    "rf": None,
                    "clause_statuses": {},
                    "counts": {},
                },
                "clause_to_predicates": clause_to_preds,
                "unknown_reason": None,
                "properties": [],
            }

        if client is None:
            return {
                **base,
                "evaluator_status": "evaluator_unavailable",
                "failure_category": "evaluator_unavailable",
                "evaluable": False,
                "requirement_coverage": None,
                "rf_all_contribution": None,
                "delivery_lower_bound": None,
                "clause_rc": None,
                "clause_rf": None,
                "unknown_reason": "no ConcirClient provided to FrozenEvaluator",
                "properties": [],
            }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cand_path = root / "candidate.cir.json"
            contract_path = root / "frozen_contract.json"
            cand_path.write_text(json.dumps(_thaw(candidate_cir), indent=2), encoding="utf-8")
            contract_path.write_text(json.dumps(_thaw(eval_spec.frozen_contract), indent=2), encoding="utf-8")

            check_res = client.check(cand_path)
            if check_res.status != "valid":
                err_outcomes = {pid: "ERROR" for plist in clause_to_preds.values() for pid in plist}
                err_scores = self.compute_clause_scores(
                    clauses=clauses_meta,
                    clause_to_predicates=clause_to_preds,
                    predicate_outcomes=err_outcomes,
                )
                return {
                    **base,
                    "evaluator_status": f"invalid_candidate:{check_res.status}",
                    "failure_category": "invalid_candidate",
                    "evaluable": False,
                    "requirement_coverage": None,
                    "rf_all_contribution": 0.0 if clauses_meta else None,
                    "delivery_lower_bound": 0.0,
                    "candidate_clause_rc": None,
                    "candidate_clause_rf": None,
                    "clause_rc": None,
                    "clause_rf": None,
                    "clause_scores": {**err_scores, "rc": None, "rf": None},
                    "clause_to_predicates": clause_to_preds,
                    "property_pass_rate": None,
                    "unknown_reason": check_res.error or check_res.stderr or None,
                    "properties": [],
                }

            explore_res = client.explore(cand_path, contract_path)
            payload = explore_res.payload or {}
            if explore_res.status == "invalid":
                return {
                    **base,
                    "evaluator_status": "invalid_eval_config",
                    "failure_category": "invalid_eval_config",
                    "evaluable": False,
                    "complete": False,
                    "requirement_coverage": None,
                    "rf_all_contribution": None,
                    "delivery_lower_bound": None,
                    "candidate_clause_rc": None,
                    "candidate_clause_rf": None,
                    "clause_rc": None,
                    "clause_rf": None,
                    "clause_scores": {
                        "total_clauses": len(clauses_meta),
                        "covered_clauses": 0,
                        "satisfied_clauses": 0,
                        "rc": None,
                        "rf": None,
                        "clause_statuses": {},
                        "counts": {},
                    },
                    "clause_to_predicates": clause_to_preds,
                    "unknown_reason": str(explore_res.error or explore_res.stderr or "backend reported invalid contract"),
                    "properties": [],
                }
            props = list(payload.get("properties") or [])
            complete = bool(payload.get("complete"))
            truncated = bool(payload.get("truncated", not complete))
            seen_out_ids: set[str] = set()
            dup_out_ids: list[str] = []
            for p in props:
                if isinstance(p, dict) and p.get("id"):
                    pid = str(p["id"])
                    if pid in seen_out_ids:
                        dup_out_ids.append(pid)
                    seen_out_ids.add(pid)
            if dup_out_ids:
                return {
                    **base,
                    "evaluator_status": "invalid_eval_config",
                    "failure_category": "duplicate_backend_predicate_id",
                    "evaluable": False,
                    "complete": False,
                    "requirement_coverage": None,
                    "rf_all_contribution": None,
                    "delivery_lower_bound": None,
                    "candidate_clause_rc": None,
                    "candidate_clause_rf": None,
                    "clause_rc": None,
                    "clause_rf": None,
                    "clause_to_predicates": clause_to_preds,
                    "unknown_reason": f"duplicate predicate IDs returned by backend: {sorted(set(dup_out_ids))}",
                    "properties": [],
                }
            passed = sum(1 for p in props if isinstance(p, dict) and str(p.get("outcome") or "").upper() == "PASS")
            unknown_cnt = sum(1 for p in props if isinstance(p, dict) and str(p.get("outcome") or "").upper() == "UNKNOWN")
            total_props = len(props)
            prop_pass_rate = (passed / total_props) if total_props > 0 else (1.0 if explore_res.status == "pass" else 0.0)
            is_unknown = (explore_res.status in ("unknown", "tool_error", "protocol_error")) or (not complete and explore_res.status != "fail") or unknown_cnt > 0
            prop_outcomes: dict[str, str] = {}
            for p in props:
                if not isinstance(p, dict) or not p.get("id"):
                    continue
                pid = str(p["id"])
                raw_out = str(p.get("outcome") or "UNKNOWN").strip().upper()
                if raw_out == "UNKNOWN":
                    prop_outcomes[pid] = "TRUNCATED" if truncated else "UNKNOWN"
                else:
                    prop_outcomes[pid] = raw_out
            clause_scores = self.compute_clause_scores(
                clauses=clauses_meta,
                clause_to_predicates=clause_to_preds,
                predicate_outcomes=prop_outcomes,
            )
            eff_rc = None if is_unknown else clause_scores["rc"]
            eff_rf = None if is_unknown else clause_scores["rf"]
            eff_contrib = (
                None
                if is_unknown
                else (round(eff_rf, 4) if (method_accepted and eff_rf is not None) else 0.0)
            )
            return {
                **base,
                "evaluator_status": str(explore_res.status),
                "evaluable": not is_unknown,
                "complete": complete,
                "property_pass_rate": round(prop_pass_rate, 4),
                "requirement_coverage": eff_rc,
                "rf_all_contribution": eff_contrib,
                "delivery_lower_bound": 0.0 if (eff_contrib is None and not method_accepted) else eff_contrib,
                "candidate_clause_rc": clause_scores["rc"],
                "candidate_clause_rf": clause_scores["rf"],
                "clause_rc": eff_rc,
                "clause_rf": eff_rf,
                "clause_scores": clause_scores,
                "clause_to_predicates": clause_to_preds,
                "unknown_reason": (
                    None
                    if not is_unknown
                    else str(payload.get("truncation_reason") or explore_res.error or f"explore outcome={explore_res.status}")
                ),
                "properties": [
                    {
                        "id": p.get("id"),
                        "kind": p.get("kind"),
                        "outcome": p.get("outcome"),
                        "scope": p.get("scope", "model"),
                        "complete": p.get("complete", complete),
                        "evidence_ref": p.get("evidence_ref"),
                    }
                    for p in props
                    if isinstance(p, dict)
                ],
            }
