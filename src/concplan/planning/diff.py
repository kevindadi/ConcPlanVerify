"""Typed structural requirement, contract, mapping, and bound diffing (P0-1)."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import Any

from .models import IntentContract


_COMMUTATIVE_PRED_KINDS = frozenset({"and", "or"})
_COMMUTATIVE_CTL_OPS = frozenset({"and", "or"})
_RESOURCE_SET_PRED_KINDS = frozenset({"holds_all", "never_holds_all"})
_SEARCH_BOUND_KEYS = frozenset(
    {"max_states", "max_depth", "max_boundary_events", "max_frames_per_thread"}
)
_SEMANTIC_BOUND_KEYS = frozenset({"max_threads"})


def _norm(text: str) -> str:
    return " ".join((text or "").split()).strip().lower()


def _canon_key(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canonicalize_expr_tree(node: Any) -> Any:
    """Canonicalize typed predicate / temporal formula trees without relying on repr or short names."""
    if isinstance(node, list):
        return [_canonicalize_expr_tree(x) for x in node]
    if not isinstance(node, dict):
        return node

    out: dict[str, Any] = {}
    for k, v in node.items():
        if k in ("description", "explanation"):
            continue
        out[k] = _canonicalize_expr_tree(v)

    kind = str(out.get("kind") or "").strip().lower()
    op = str(out.get("op") or "").strip().lower()

    if kind in _COMMUTATIVE_PRED_KINDS and isinstance(out.get("predicates"), list):
        out["predicates"] = sorted(out["predicates"], key=_canon_key)
    if kind in _RESOURCE_SET_PRED_KINDS and isinstance(out.get("resources"), list):
        out["resources"] = sorted(str(r) for r in out["resources"])
    if op in _COMMUTATIVE_CTL_OPS:
        if isinstance(out.get("args"), list):
            out["args"] = sorted(out["args"], key=_canon_key)
        elif "lhs" in out and "rhs" in out:
            pair = sorted([out.pop("lhs"), out.pop("rhs")], key=_canon_key)
            out["args"] = pair
    return out


def _effective_non_vacuous(prop: dict[str, Any]) -> bool:
    if "non_vacuous" in prop and prop["non_vacuous"] is not None:
        return bool(prop["non_vacuous"])
    kind = str(prop.get("kind") or "").strip().lower()
    if kind in {"always_reachable", "before_completion", "action_sequence"}:
        return True
    if kind == "pattern":
        pat = str(prop.get("pattern") or "").strip().lower()
        return pat in {"precedence", "triggers"}
    return False


def _canonical_property_structure(prop: dict[str, Any]) -> dict[str, Any]:
    """Extract semantically binding structure of a contract property (excluding id/req/metadata)."""
    skip_keys = {"id", "req", "description", "non_vacuous"}
    body = {
        k: _canonicalize_expr_tree(v)
        for k, v in prop.items()
        if k not in skip_keys
    }
    body["_effective_non_vacuous"] = _effective_non_vacuous(prop)
    return body


def _canonical_preserved_structure(item: dict[str, Any]) -> dict[str, Any]:
    """Extract semantically binding structure of a contract.preserved obligation."""
    skip_keys = {"req", "description"}
    return {
        k: _canonicalize_expr_tree(v)
        for k, v in item.items()
        if k not in skip_keys
    }


def _canonical_domain_invariant_structure(inv: dict[str, Any]) -> dict[str, Any]:
    """Extract semantically binding structure of a contract.domain_invariants entry."""
    skip_keys = {"id", "description"}
    out: dict[str, Any] = {}
    for k, v in inv.items():
        if k in skip_keys:
            continue
        if k == "scope" and isinstance(v, dict):
            scope_norm = {
                sk: sorted(str(x).strip() for x in (sv or []) if str(x).strip())
                for sk, sv in v.items()
                if sv
            }
            if scope_norm:
                out["scope"] = scope_norm
        else:
            out[k] = _canonicalize_expr_tree(v)
    if str(out.get("kind") or "").strip().lower() == "predicate":
        out.setdefault("check_err_exits", True)
    return out


def _norm_req_set(raw_req: Any) -> list[str]:
    return sorted({str(x).strip() for x in (raw_req or []) if str(x).strip()})


@dataclass
class RequirementDiff:
    """Structured diff comparing baseline vs revised IntentContract and formal contract."""

    dropped_goals: list[dict[str, Any]] = field(default_factory=list)
    weakened_goals: list[dict[str, Any]] = field(default_factory=list)
    added_strengthening_assumptions: list[dict[str, Any]] = field(default_factory=list)
    added_design_choice_assumptions: list[dict[str, Any]] = field(default_factory=list)
    dropped_subtasks: list[dict[str, Any]] = field(default_factory=list)
    scope_narrowing: list[str] = field(default_factory=list)
    removed_contract_properties: list[dict[str, Any]] = field(default_factory=list)
    modified_contract_properties: list[dict[str, Any]] = field(default_factory=list)
    removed_domain_invariants: list[dict[str, Any]] = field(default_factory=list)
    modified_domain_invariants: list[dict[str, Any]] = field(default_factory=list)
    removed_or_weakened_preserved: list[dict[str, Any]] = field(default_factory=list)
    broken_requirement_mappings: list[dict[str, Any]] = field(default_factory=list)
    bound_conflicts: list[dict[str, Any]] = field(default_factory=list)
    duplicate_or_dangling_ids: list[str] = field(default_factory=list)
    search_budget_changes: dict[str, Any] = field(default_factory=dict)
    preserves_requirements: bool = True
    requires_user_approval: bool = False
    reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "preserves_requirements": self.preserves_requirements,
            "requires_user_approval": self.requires_user_approval,
            "reasons": list(self.reasons),
            "dropped_goals": copy.deepcopy(self.dropped_goals),
            "weakened_goals": copy.deepcopy(self.weakened_goals),
            "added_strengthening_assumptions": copy.deepcopy(self.added_strengthening_assumptions),
            "added_design_choice_assumptions": copy.deepcopy(self.added_design_choice_assumptions),
            "dropped_subtasks": copy.deepcopy(self.dropped_subtasks),
            "scope_narrowing": list(self.scope_narrowing),
            "removed_contract_properties": copy.deepcopy(self.removed_contract_properties),
            "modified_contract_properties": copy.deepcopy(self.modified_contract_properties),
            "removed_domain_invariants": copy.deepcopy(self.removed_domain_invariants),
            "modified_domain_invariants": copy.deepcopy(self.modified_domain_invariants),
            "removed_or_weakened_preserved": copy.deepcopy(self.removed_or_weakened_preserved),
            "broken_requirement_mappings": copy.deepcopy(self.broken_requirement_mappings),
            "bound_conflicts": copy.deepcopy(self.bound_conflicts),
            "duplicate_or_dangling_ids": list(self.duplicate_or_dangling_ids),
            "search_budget_changes": copy.deepcopy(self.search_budget_changes),
        }


def _coerce_intent(intent: IntentContract | dict[str, Any]) -> IntentContract:
    if isinstance(intent, IntentContract):
        return intent
    return IntentContract.from_raw(intent)


def _check_ids_and_dangling(intent: IntentContract, contract: dict[str, Any], diff: RequirementDiff) -> None:
    goal_ids: list[str] = [g.id for g in intent.goals]
    seen_g: set[str] = set()
    for gid in goal_ids:
        if gid in seen_g:
            diff.duplicate_or_dangling_ids.append(f"duplicate_goal_id:{gid}")
        seen_g.add(gid)

    seen_a: set[str] = set()
    for a in intent.assumptions:
        if a.id in seen_a:
            diff.duplicate_or_dangling_ids.append(f"duplicate_assumption_id:{a.id}")
        seen_a.add(a.id)

    prop_ids: list[str] = []
    seen_p: set[str] = set()
    for p in contract.get("properties") or []:
        if not isinstance(p, dict):
            continue
        pid = str(p.get("id") or "").strip()
        if pid:
            prop_ids.append(pid)
            if pid in seen_p:
                diff.duplicate_or_dangling_ids.append(f"duplicate_property_id:{pid}")
            seen_p.add(pid)
        for req_id in _norm_req_set(p.get("req")):
            if seen_g and req_id not in seen_g:
                diff.duplicate_or_dangling_ids.append(f"dangling_property_req:{pid or '?'}->{req_id}")

    for d in contract.get("domain_invariants") or []:
        if not isinstance(d, dict):
            continue
        did = str(d.get("id") or "").strip()
        if did:
            if did in seen_p:
                diff.duplicate_or_dangling_ids.append(f"duplicate_property_id:{did}")
            seen_p.add(did)

    for m in intent.requirement_mappings:
        if not isinstance(m, dict):
            continue
        cid = str(m.get("clause_id") or "").strip()
        pid = str(m.get("contract_property_id") or m.get("property_id") or "").strip()
        if cid and seen_g and cid not in seen_g:
            diff.duplicate_or_dangling_ids.append(f"dangling_mapping_clause:{cid}")
        if pid and pid not in seen_p:
            diff.duplicate_or_dangling_ids.append(f"dangling_mapping_property:{cid}->{pid}")


def diff_intent_contracts(
    prev_intent: IntentContract | dict[str, Any],
    next_intent: IntentContract | dict[str, Any],
    prev_contract: dict[str, Any] | None = None,
    next_contract: dict[str, Any] | None = None,
) -> RequirementDiff:
    """Compare baseline vs revised intent + contract to detect requirement loss/weakening."""
    prev = _coerce_intent(prev_intent)
    nxt = _coerce_intent(next_intent)
    c_prev = prev_contract if prev_contract is not None else prev.contract
    c_next = next_contract if next_contract is not None else nxt.contract

    diff = RequirementDiff()
    _check_ids_and_dangling(nxt, c_next, diff)

    # 1. Goals: every baseline mandatory goal must survive without dropping or weakening.
    next_by_id = {g.id: g for g in nxt.goals}
    next_by_norm_desc = {_norm(g.description): g for g in nxt.goals if _norm(g.description)}
    for g_prev in prev.goals:
        if not g_prev.mandatory:
            continue
        g_next = next_by_id.get(g_prev.id)
        if g_next is None and _norm(g_prev.description):
            g_next = next_by_norm_desc.get(_norm(g_prev.description))
        if g_next is None:
            diff.dropped_goals.append(g_prev.as_dict())
            continue
        weak_reasons: list[str] = []
        if not g_next.mandatory:
            weak_reasons.append("mandatory_downgraded_to_false")
        if g_prev.verifiable and not g_next.verifiable:
            weak_reasons.append("verifiable_downgraded_to_false")
        if g_prev.category != g_next.category:
            weak_reasons.append(f"category_changed:{g_prev.category}->{g_next.category}")
        if _norm(g_prev.description) != _norm(g_next.description):
            weak_reasons.append("description_modified")
        prev_sources = {_norm(x) for x in g_prev.source_clauses if _norm(x)}
        next_sources = {_norm(x) for x in g_next.source_clauses if _norm(x)}
        missing_sources = sorted(prev_sources - next_sources)
        if missing_sources:
            weak_reasons.append(f"missing_source_clauses:{','.join(missing_sources)}")
        if weak_reasons:
            diff.weakened_goals.append(
                {
                    "id": g_prev.id,
                    "reasons": weak_reasons,
                    "before": g_prev.as_dict(),
                    "after": g_next.as_dict(),
                }
            )

    # 2. Assumptions: new environment / verification_bound assumptions restrict validity.
    prev_assumptions = {
        (a.kind, _norm(a.dimension), _norm(a.assumption)) for a in prev.assumptions
    }
    prev_assumption_ids = {a.id: a for a in prev.assumptions}
    for a_next in nxt.assumptions:
        sig = (a_next.kind, _norm(a_next.dimension), _norm(a_next.assumption))
        if sig in prev_assumptions:
            continue
        prev_same_id = prev_assumption_ids.get(a_next.id)
        if prev_same_id and _norm(prev_same_id.assumption) == _norm(a_next.assumption) and prev_same_id.kind == a_next.kind:
            continue
        if a_next.kind in {"environment", "verification_bound"}:
            diff.added_strengthening_assumptions.append(a_next.as_dict())
        else:
            diff.added_design_choice_assumptions.append(a_next.as_dict())

    # 3. Subtasks: concurrent roles / target functions must not silently vanish or cross-module swap.
    def _norm_fqn(name: str) -> str:
        s = str(name).strip()
        return s if "::" in s else f"main::{s}"

    next_subtasks = {st.id: st for st in nxt.subtasks}
    next_fns = {fn.strip() for st in nxt.subtasks for fn in st.target_functions if str(fn).strip()}
    next_full_roles = {r.strip() for r in nxt.entities.roles if str(r).strip()}
    for st in nxt.subtasks:
        if st.name:
            mod = (st.module or "main").strip() or "main"
            next_full_roles.add(f"{mod}::{st.name.strip()}")
    next_norm_targets = {_norm_fqn(x) for x in (next_fns | next_full_roles)}

    def _fn_preserved(fn: str) -> bool:
        fn_clean = str(fn).strip()
        if not fn_clean:
            return True
        if fn_clean in next_fns or fn_clean in next_full_roles:
            return True
        return _norm_fqn(fn_clean) in next_norm_targets

    for st_prev in prev.subtasks:
        if st_prev.kind != "concurrent_role" and not st_prev.target_functions:
            continue
        st_next = next_subtasks.get(st_prev.id)
        if st_next is None:
            if st_prev.target_functions:
                fns_covered = all(_fn_preserved(fn) for fn in st_prev.target_functions)
            else:
                role_fqn = f"{st_prev.module}::{st_prev.name}" if st_prev.module and st_prev.name else st_prev.name
                fns_covered = bool(role_fqn) and _fn_preserved(role_fqn)
            if fns_covered:
                continue
            diff.dropped_subtasks.append(st_prev.as_dict())
        else:
            missing_fns = [
                fn
                for fn in st_prev.target_functions
                if not _fn_preserved(fn)
            ]
            if missing_fns:
                diff.dropped_subtasks.append(
                    {
                        "id": st_prev.id,
                        "missing_target_functions": missing_fns,
                    }
                )

    # 4. Scope: removed verified_concurrency items or newly deferred items require confirmation.
    next_verified = {_norm(x) for x in nxt.scope.verified_concurrency}
    for item in prev.scope.verified_concurrency:
        if _norm(item) and _norm(item) not in next_verified:
            diff.scope_narrowing.append(f"removed_verified_concurrency:{item}")
    prev_deferred = {_norm(str(d.get("name") or d)) for d in prev.scope.deferred_sequential}
    for d in nxt.scope.deferred_sequential:
        dname = str(d.get("name") or d)
        if _norm(dname) and _norm(dname) not in prev_deferred:
            diff.scope_narrowing.append(f"added_deferred_sequential:{dname}")

    # 5. Formal contract properties: compare canonical predicate/formula/quantifier structure & req links.
    prev_props = [p for p in (c_prev.get("properties") or []) if isinstance(p, dict)]
    next_props = [p for p in (c_next.get("properties") or []) if isinstance(p, dict)]
    next_by_pid: dict[str, list[dict[str, Any]]] = {}
    for np in next_props:
        npid = str(np.get("id") or "").strip()
        if npid:
            next_by_pid.setdefault(npid, []).append(np)
    next_by_struct: dict[str, list[dict[str, Any]]] = {}
    for np in next_props:
        sk = _canon_key(_canonical_property_structure(np))
        next_by_struct.setdefault(sk, []).append(np)

    for p in prev_props:
        pid = str(p.get("id") or "").strip()
        prev_struct = _canonical_property_structure(p)
        prev_sk = _canon_key(prev_struct)
        prev_req = _norm_req_set(p.get("req"))

        matched_list = next_by_pid.get(pid) if pid else None
        if matched_list:
            cand = matched_list[0]
            cand_struct = _canonical_property_structure(cand)
            cand_sk = _canon_key(cand_struct)
            cand_req = _norm_req_set(cand.get("req"))
            if prev_sk != cand_sk:
                diff.modified_contract_properties.append(
                    {
                        "id": pid,
                        "kind_before": p.get("kind"),
                        "kind_after": cand.get("kind"),
                        "before": prev_struct,
                        "after": cand_struct,
                    }
                )
            missing_reqs = sorted(set(prev_req) - set(cand_req))
            if missing_reqs:
                diff.broken_requirement_mappings.append(
                    {
                        "kind": "property_req_removed",
                        "property_id": pid,
                        "missing_clauses": missing_reqs,
                        "before_req": prev_req,
                        "after_req": cand_req,
                    }
                )
            continue

        # No ID match (or no ID): require matching canonical structure with non-shrinking req clauses.
        struct_matches = next_by_struct.get(prev_sk) or []
        if not struct_matches:
            diff.removed_contract_properties.append(copy.deepcopy(p))
            continue
        if prev_req and not any(set(prev_req).issubset(set(_norm_req_set(m.get("req")))) for m in struct_matches):
            diff.broken_requirement_mappings.append(
                {
                    "kind": "property_req_removed",
                    "property_id": pid or "(unlabeled)",
                    "missing_clauses": prev_req,
                    "before_req": prev_req,
                    "after_req": _norm_req_set(struct_matches[0].get("req")),
                }
            )

    # 5b. Domain invariants (`contract.domain_invariants`): must not be dropped or modified.
    prev_doms = [d for d in (c_prev.get("domain_invariants") or []) if isinstance(d, dict)]
    next_doms = [d for d in (c_next.get("domain_invariants") or []) if isinstance(d, dict)]
    next_dom_by_id: dict[str, dict[str, Any]] = {}
    next_dom_by_sk: dict[str, list[dict[str, Any]]] = {}
    for nd in next_doms:
        ndid = str(nd.get("id") or "").strip()
        if ndid and ndid not in next_dom_by_id:
            next_dom_by_id[ndid] = nd
        sk = _canon_key(_canonical_domain_invariant_structure(nd))
        next_dom_by_sk.setdefault(sk, []).append(nd)

    for d in prev_doms:
        did = str(d.get("id") or "").strip()
        prev_struct = _canonical_domain_invariant_structure(d)
        prev_sk = _canon_key(prev_struct)
        cand = next_dom_by_id.get(did) if did else None
        if cand is not None:
            cand_struct = _canonical_domain_invariant_structure(cand)
            if _canon_key(cand_struct) != prev_sk:
                diff.modified_domain_invariants.append(
                    {
                        "id": did,
                        "kind_before": d.get("kind"),
                        "kind_after": cand.get("kind"),
                        "before": prev_struct,
                        "after": cand_struct,
                    }
                )
            continue
        if not next_dom_by_sk.get(prev_sk):
            diff.removed_domain_invariants.append(copy.deepcopy(d))

    # 6. Preserved obligations (`contract.preserved`): must not be dropped or weakened.
    prev_pres = [p for p in (c_prev.get("preserved") or []) if isinstance(p, dict)]
    next_pres = [p for p in (c_next.get("preserved") or []) if isinstance(p, dict)]
    next_pres_by_sk: dict[str, list[dict[str, Any]]] = {}
    for item in next_pres:
        sk = _canon_key(_canonical_preserved_structure(item))
        next_pres_by_sk.setdefault(sk, []).append(item)

    for item in prev_pres:
        sk = _canon_key(_canonical_preserved_structure(item))
        matches = next_pres_by_sk.get(sk) or []
        if not matches:
            diff.removed_or_weakened_preserved.append(copy.deepcopy(item))
            continue
        prev_req = _norm_req_set(item.get("req"))
        if prev_req and not any(set(prev_req).issubset(set(_norm_req_set(m.get("req")))) for m in matches):
            diff.broken_requirement_mappings.append(
                {
                    "kind": "preserved_req_removed",
                    "description": item.get("description"),
                    "missing_clauses": prev_req,
                    "before_req": prev_req,
                    "after_req": _norm_req_set(matches[0].get("req")),
                }
            )

    # 7. Explicit `requirement_mappings`: baseline clause -> property/scir links must survive,
    #    and every declared `scir_targets` entry must ground to a valid role/resource/function.
    valid_targets = (
        {str(r).strip() for r in nxt.entities.roles if str(r).strip()}
        | {str(r).strip() for r in nxt.entities.resources if str(r).strip()}
        | {str(fn).strip() for st in nxt.subtasks for fn in st.target_functions if str(fn).strip()}
    )
    valid_short_targets = {t.split("::")[-1] for t in valid_targets}

    def _target_grounded(t: str) -> bool:
        if not valid_targets:
            return True
        if t in valid_targets:
            return True
        if "::" not in t:
            return t in valid_short_targets
        return False

    next_maps = [m for m in nxt.requirement_mappings if isinstance(m, dict)]
    for m in next_maps:
        cid = str(m.get("clause_id") or "").strip()
        pid = str(m.get("contract_property_id") or m.get("property_id") or "").strip()
        for t in (m.get("scir_targets") or []):
            ts = str(t).strip()
            if ts and not _target_grounded(ts):
                diff.broken_requirement_mappings.append(
                    {
                        "kind": "dangling_scir_target",
                        "clause_id": cid,
                        "contract_property_id": pid,
                        "dangling_target": ts,
                    }
                )
    for m_prev in prev.requirement_mappings:
        if not isinstance(m_prev, dict):
            continue
        cid = str(m_prev.get("clause_id") or "").strip()
        pid = str(m_prev.get("contract_property_id") or m_prev.get("property_id") or "").strip()
        prev_targets = {str(t).strip() for t in (m_prev.get("scir_targets") or []) if str(t).strip()}
        same_links = [
            m for m in next_maps
            if str(m.get("clause_id") or "").strip() == cid
            and str(m.get("contract_property_id") or m.get("property_id") or "").strip() == pid
        ]
        if not same_links:
            diff.broken_requirement_mappings.append(
                {
                    "kind": "removed_requirement_mapping",
                    "clause_id": cid,
                    "contract_property_id": pid,
                    "before": copy.deepcopy(m_prev),
                }
            )
            continue
        if prev_targets and not any(
            prev_targets.issubset({str(t).strip() for t in (m.get("scir_targets") or []) if str(t).strip()})
            for m in same_links
        ):
            diff.broken_requirement_mappings.append(
                {
                    "kind": "weakened_requirement_mapping_targets",
                    "clause_id": cid,
                    "contract_property_id": pid,
                    "before": copy.deepcopy(m_prev),
                }
            )

    # 8. Semantic bounds vs search budgets (`contract.bounds`).
    b_prev = dict(c_prev.get("bounds") or {}) if isinstance(c_prev.get("bounds"), dict) else {}
    b_next = dict(c_next.get("bounds") or {}) if isinstance(c_next.get("bounds"), dict) else {}
    concurrent_subtasks = sum(
        1 for st in prev.subtasks if st.kind == "concurrent_role" or bool(st.target_functions)
    )
    required_roles = max(len(prev.entities.roles), concurrent_subtasks)
    if "max_threads" in b_next:
        mt_next = int(b_next["max_threads"])
        mt_prev = int(b_prev["max_threads"]) if "max_threads" in b_prev else None
        if mt_next < required_roles or (mt_prev is not None and mt_next < mt_prev):
            diff.bound_conflicts.append(
                {
                    "kind": "semantic_bound_below_required_workers",
                    "bound": "max_threads",
                    "value": mt_next,
                    "required_workers": required_roles,
                    "previous": mt_prev,
                }
            )
    for k in sorted((set(b_prev) | set(b_next)) - _SEMANTIC_BOUND_KEYS):
        if b_prev.get(k) != b_next.get(k):
            diff.search_budget_changes[k] = {"before": b_prev.get(k), "after": b_next.get(k)}
            if k not in _SEARCH_BOUND_KEYS:
                diff.bound_conflicts.append(
                    {"kind": "unknown_bound_changed", "bound": k, "before": b_prev.get(k), "after": b_next.get(k)}
                )
            elif b_next.get(k) is not None and int(b_next[k]) <= 0:
                diff.bound_conflicts.append(
                    {"kind": "non_positive_search_bound", "bound": k, "value": b_next.get(k)}
                )

    reasons: list[str] = []
    if diff.dropped_goals:
        reasons.append(f"dropped_mandatory_goals={len(diff.dropped_goals)}")
    if diff.weakened_goals:
        reasons.append(f"weakened_mandatory_goals={len(diff.weakened_goals)}")
    if diff.added_strengthening_assumptions:
        reasons.append(f"added_strengthening_assumptions={len(diff.added_strengthening_assumptions)}")
    if diff.dropped_subtasks:
        reasons.append(f"dropped_subtasks={len(diff.dropped_subtasks)}")
    if diff.scope_narrowing:
        reasons.append(f"scope_narrowing={len(diff.scope_narrowing)}")
    if diff.removed_contract_properties:
        reasons.append(f"removed_contract_properties={len(diff.removed_contract_properties)}")
    if diff.modified_contract_properties:
        reasons.append(
            "modified_contract_properties="
            + ",".join(str(x.get("id") or "?") for x in diff.modified_contract_properties)
        )
    if diff.removed_domain_invariants:
        reasons.append(f"removed_domain_invariants={len(diff.removed_domain_invariants)}")
    if diff.modified_domain_invariants:
        reasons.append(
            "modified_domain_invariants="
            + ",".join(str(x.get("id") or "?") for x in diff.modified_domain_invariants)
        )
    if diff.removed_or_weakened_preserved:
        reasons.append(f"removed_or_weakened_preserved={len(diff.removed_or_weakened_preserved)}")
    if diff.broken_requirement_mappings:
        clauses = ",".join(
            str(x.get("clause_id") or ",".join(x.get("missing_clauses") or []))
            for x in diff.broken_requirement_mappings
        )
        reasons.append(f"broken_requirement_mappings={clauses}")
    if diff.bound_conflicts:
        reasons.append(
            "bound_conflicts=" + ",".join(str(x.get("bound") or x.get("kind")) for x in diff.bound_conflicts)
        )
    if diff.duplicate_or_dangling_ids:
        reasons.append("duplicate_or_dangling_ids=" + ",".join(diff.duplicate_or_dangling_ids))

    diff.reasons = reasons
    diff.preserves_requirements = len(reasons) == 0
    diff.requires_user_approval = not diff.preserves_requirements
    return diff


def diff_contract_only(
    prev_contract: dict[str, Any],
    next_contract: dict[str, Any],
) -> RequirementDiff:
    """Compare two standalone contracts (protocol properties, preserved obligations, and domain_invariants)."""
    dummy_prev = IntentContract.from_raw({"title": "baseline", "contract": prev_contract})
    dummy_next = IntentContract.from_raw({"title": "candidate", "contract": next_contract})
    return diff_intent_contracts(
        dummy_prev,
        dummy_next,
        prev_contract=prev_contract,
        next_contract=next_contract,
    )
