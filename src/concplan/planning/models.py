"""Data models for v7 NL-only Verified Plan Mode."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.json_utils import sha256_text, write_json
from ..formalize.models import DomainTypeEntity, GroundedEntities, ResourceEntity


VALID_ASSUMPTION_KINDS = frozenset({"environment", "design_choice", "verification_bound"})


def _canonical_json_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return sha256_text(canonical)


def compute_plan_hash(contract: dict[str, Any], scir: dict[str, Any]) -> str:
    """Compute legacy canonical hash over contract + SCIR only (schema v1)."""
    return _canonical_json_hash({"contract": contract, "scir": scir})


def _normalize_md(text: str) -> str:
    return (text or "").replace("\r\n", "\n")


def compute_bundle_hash(
    *,
    plan_schema_version: int = 2,
    nl_spec: str = "",
    plan_md: str = "",
    intent: dict[str, Any] | IntentContract,
    contract: dict[str, Any],
    scir: dict[str, Any],
    lowered_cir: dict[str, Any] | None,
    repaired_cir: dict[str, Any] | None,
    trace_map: dict[str, Any] | None,
    verification_config: dict[str, Any] | None = None,
    proof_summary: dict[str, Any] | ProofSummary,
    authorized_intent: dict[str, Any] | None = None,
    task_identity_id: str | None = None,
    previous_plan_hash: str | None = None,
) -> str:
    """Compute canonical v2 plan hash binding all real build, plan-text, provenance, and proof inputs."""
    intent_dict = intent.as_dict() if hasattr(intent, "as_dict") else copy.deepcopy(intent)
    proof_dict = (
        proof_summary.as_dict()
        if hasattr(proof_summary, "as_dict")
        else copy.deepcopy(proof_summary)
    )
    payload: dict[str, Any] = {
        "plan_schema_version": int(plan_schema_version),
        "nl_spec": nl_spec,
        "plan_md": _normalize_md(plan_md),
        "intent": intent_dict,
        "contract": contract,
        "scir": scir,
        "lowered_cir": lowered_cir,
        "repaired_cir": repaired_cir,
        "trace_map": trace_map,
        "verification_config": copy.deepcopy(verification_config or {}),
        "proof_summary": proof_dict,
    }
    if authorized_intent is not None:
        payload["authorized_intent"] = copy.deepcopy(authorized_intent)
    if task_identity_id is not None:
        payload["task_identity_id"] = str(task_identity_id)
    if previous_plan_hash is not None:
        payload["previous_plan_hash"] = str(previous_plan_hash)
    return _canonical_json_hash(payload)


@dataclass
class GoalItem:
    """One extracted concurrency or sequential-scope goal (`G1..Gn`)."""

    id: str
    category: str = "safety"  # safety | liveness | reachability | sequential_scope
    verifiable: bool = True
    description: str = ""
    mandatory: bool = True
    source_clauses: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.id = str(self.id).strip() or "G1"
        self.category = str(self.category or "safety").strip().lower()
        if self.category in {"sequential_scope", "sequential_hole"}:
            self.verifiable = False
        self.description = str(self.description).strip()
        self.mandatory = bool(self.mandatory)
        self.source_clauses = [str(c).strip() for c in (self.source_clauses or []) if str(c).strip()]

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "verifiable": bool(self.verifiable),
            "description": self.description,
            "mandatory": bool(self.mandatory),
            "source_clauses": list(self.source_clauses),
        }

    @classmethod
    def from_raw(cls, raw: Any, *, fallback_index: int = 1) -> "GoalItem":
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, str):
            return cls(id=f"G{fallback_index}", description=raw.strip())
        if not isinstance(raw, dict):
            raise ValueError(f"invalid goal entry: {raw!r}")
        gid = str(raw.get("id") or f"G{fallback_index}").strip()
        cat = str(raw.get("category") or "safety").strip().lower()
        verifiable = raw.get("verifiable")
        if not isinstance(verifiable, bool):
            verifiable = cat not in {"sequential_scope", "sequential_hole"}
        desc = str(raw.get("description") or raw.get("text") or "").strip()
        mandatory_raw = raw.get("mandatory")
        mandatory = bool(mandatory_raw) if isinstance(mandatory_raw, bool) else True
        source_clauses = [
            str(x).strip()
            for x in (raw.get("source_clauses") or [])
            if str(x).strip()
        ]
        return cls(
            id=gid,
            category=cat,
            verifiable=verifiable,
            description=desc,
            mandatory=mandatory,
            source_clauses=source_clauses,
        )


@dataclass
class AssumptionItem:
    """One explicit engineering default assumption (`A1..Ak`)."""

    id: str
    dimension: str
    assumption: str
    rationale: str = ""
    override_hint: str = ""
    kind: str = "environment"  # environment | design_choice | verification_bound

    def __post_init__(self) -> None:
        self.id = str(self.id).strip() or "A1"
        self.dimension = str(self.dimension or "general").strip() or "general"
        self.assumption = str(self.assumption or "").strip()
        kind = str(self.kind or "environment").strip().lower()
        if kind not in VALID_ASSUMPTION_KINDS:
            raise ValueError(
                f"invalid assumption kind {kind!r}; expected one of {sorted(VALID_ASSUMPTION_KINDS)}"
            )
        self.kind = kind

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "dimension": self.dimension,
            "assumption": self.assumption,
            "rationale": self.rationale,
            "override_hint": self.override_hint,
            "kind": self.kind,
        }

    @classmethod
    def from_raw(cls, raw: Any, *, fallback_index: int = 1) -> "AssumptionItem":
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, str):
            return cls(id=f"A{fallback_index}", dimension="general", assumption=raw.strip())
        if not isinstance(raw, dict):
            raise ValueError(f"invalid assumption entry: {raw!r}")
        dim = str(raw.get("dimension") or "general").strip()
        raw_kind = raw.get("kind")
        if raw_kind is not None:
            kind = str(raw_kind).strip().lower()
        elif "bound" in dim.lower():
            kind = "verification_bound"
        elif dim.lower() in {"general", "design", "concurrency", "architecture"}:
            kind = "design_choice"
        else:
            kind = "environment"
        return cls(
            id=str(raw.get("id") or f"A{fallback_index}").strip(),
            dimension=dim,
            assumption=str(raw.get("assumption") or raw.get("default") or "").strip(),
            rationale=str(raw.get("rationale") or raw.get("reason") or "").strip(),
            override_hint=str(raw.get("override_hint") or "").strip(),
            kind=kind,
        )


@dataclass
class ScopeSpec:
    """Explicit separation between model-checked concurrency and deferred sequential logic."""

    verified_concurrency: list[str] = field(default_factory=list)
    deferred_sequential: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "verified_concurrency": list(self.verified_concurrency),
            "deferred_sequential": [dict(d) for d in self.deferred_sequential],
        }

    @classmethod
    def from_raw(cls, raw: Any) -> "ScopeSpec":
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            return cls()
        verified = [str(x).strip() for x in (raw.get("verified_concurrency") or []) if str(x).strip()]
        deferred: list[dict[str, Any]] = []
        for item in raw.get("deferred_sequential") or []:
            if isinstance(item, dict):
                deferred.append(dict(item))
            elif str(item).strip():
                deferred.append({"name": str(item).strip(), "kind": "fn_body", "description": ""})
        return cls(verified_concurrency=verified, deferred_sequential=deferred)


@dataclass
class SubtaskSpec:
    """One decomposed verification and code-refinement subtask (`T1..Tm`)."""

    id: str
    name: str
    kind: str = "concurrent_role"  # domain_types | concurrent_role | coordinator
    title: str = ""
    module: str = "main"
    target_types: list[str] = field(default_factory=list)
    target_functions: list[str] = field(default_factory=list)
    reads_resources: list[str] = field(default_factory=list)
    writes_resources: list[str] = field(default_factory=list)
    intra_task_logic: str = ""
    inter_task_protocol: str = ""
    goals: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.id = str(self.id).strip() or "T1"
        self.name = str(self.name).strip() or self.id.lower()
        self.kind = str(self.kind or "concurrent_role").strip().lower()
        if not self.title:
            self.title = self.name.replace("_", " ").title()

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "kind": self.kind,
            "title": self.title,
            "module": self.module,
            "target_types": list(self.target_types),
            "target_functions": list(self.target_functions),
            "reads_resources": list(self.reads_resources),
            "writes_resources": list(self.writes_resources),
            "intra_task_logic": self.intra_task_logic,
            "inter_task_protocol": self.inter_task_protocol,
            "goals": list(self.goals),
        }

    @classmethod
    def from_raw(cls, raw: Any, *, fallback_index: int = 1) -> "SubtaskSpec":
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            raise ValueError(f"invalid subtask entry: {raw!r}")
        tid = str(raw.get("id") or f"T{fallback_index}").strip()
        name = str(raw.get("name") or tid.lower()).strip()
        return cls(
            id=tid,
            name=name,
            kind=str(raw.get("kind") or "concurrent_role").strip().lower(),
            title=str(raw.get("title") or name.replace("_", " ").title()).strip(),
            module=str(raw.get("module") or "main").strip() or "main",
            target_types=[str(x).strip() for x in (raw.get("target_types") or []) if str(x).strip()],
            target_functions=[str(x).strip() for x in (raw.get("target_functions") or []) if str(x).strip()],
            reads_resources=[str(x).strip() for x in (raw.get("reads_resources") or []) if str(x).strip()],
            writes_resources=[str(x).strip() for x in (raw.get("writes_resources") or []) if str(x).strip()],
            intra_task_logic=str(raw.get("intra_task_logic") or "").strip(),
            inter_task_protocol=str(raw.get("inter_task_protocol") or "").strip(),
            goals=[str(x).strip() for x in (raw.get("goals") or []) if str(x).strip()],
        )


def _derive_default_subtasks(entities: GroundedEntities, goals: list[GoalItem]) -> list[SubtaskSpec]:
    subtasks: list[SubtaskSpec] = []
    idx = 1
    if entities.domain_types:
        dt_names = [dt.name for dt in entities.domain_types]
        subtasks.append(
            SubtaskSpec(
                id=f"T{idx}",
                name="domain_types",
                kind="domain_types",
                title="Pure Domain Data Types",
                module="main",
                target_types=dt_names,
                intra_task_logic="Define pure domain structs with Send + Sync + Clone + Default + 'static and helper methods.",
                inter_task_protocol="Shared immutable/owned payload definitions used by worker roles; zero internal locks.",
                goals=[g.id for g in goals if not g.verifiable] or [g.id for g in goals[:1]],
            )
        )
        idx += 1
    verifiable_goals = [g.id for g in goals if g.verifiable] or [g.id for g in goals[:1]]
    for role in entities.roles:
        fn_fqn = role if "::" in role else f"main::{role}"
        subtasks.append(
            SubtaskSpec(
                id=f"T{idx}",
                name=role.split("::")[-1],
                kind="concurrent_role",
                title=f"Worker Role `{role}`",
                module="main",
                target_functions=[fn_fqn],
                reads_resources=list(entities.resources),
                writes_resources=list(entities.resources),
                intra_task_logic=f"Execute sequential updates and return cleanly inside `{fn_fqn}`.",
                inter_task_protocol="Follow global lock acquisition ordering and verified synchronization handshakes.",
                goals=verifiable_goals,
            )
        )
        idx += 1
    return subtasks


@dataclass
class IntentContract:
    """Compressed Stage 1 output: NL -> Goals, Explicit Assumptions, Scope, Entities & Contract."""

    title: str
    summary: str
    goals: list[GoalItem]
    assumptions: list[AssumptionItem]
    scope: ScopeSpec
    entities: GroundedEntities
    contract: dict[str, Any]
    subtasks: list[SubtaskSpec] = field(default_factory=list)
    requirement_mappings: list[dict[str, Any]] = field(default_factory=list)
    source_nl: str = ""
    schema: str = "concplan-intent-contract/1"

    def goal_map(self) -> dict[str, str]:
        return {g.id: g.description for g in self.goals}

    def to_validation_context(self) -> dict[str, Any]:
        """Adapt IntentContract into the shape consumed by `concir-backend validate-contract`."""
        return {
            "entities": self.entities.as_dict(),
            "clauses": [
                {"id": g.id, "verifiable": bool(g.verifiable)}
                for g in self.goals
            ],
        }

    def render_context_markdown(self) -> str:
        """Render concise intent, assumptions, and symbol table for SCIR & Rust synthesis."""
        lines = [f"# {self.title}", ""]
        if self.summary:
            lines += [self.summary, ""]
        lines.append("## Goals")
        for g in self.goals:
            marker = "[V]" if g.verifiable else "[SEQ]"
            lines.append(f"- **{g.id}** {marker} ({g.category}): {g.description}")
        lines += ["", "## Explicit Assumptions"]
        for a in self.assumptions:
            lines.append(f"- **{a.id}** ({a.dimension}): {a.assumption}")
        lines += ["", "## Grounded Entities (`main` module)"]
        lines.append(f"- Roles: {', '.join(self.entities.roles) or 'none'}")
        res_desc: list[str] = []
        spec_map = {r.name: r for r in self.entities.resource_specs}
        for rname in self.entities.resources:
            rs = spec_map.get(rname)
            if rs and rs.kind:
                dom = f", domain={rs.domain}" if rs.domain else ""
                ini = f", init={rs.init!r}" if rs.init is not None else ""
                res_desc.append(f"{rname} ({rs.kind}{dom}{ini})")
            else:
                res_desc.append(rname)
        lines.append(f"- Resources: {', '.join(res_desc) or 'none'}")
        if self.entities.domain_types:
            dts = [f"{dt.name} ({dt.kind}: {dt.description})" for dt in self.entities.domain_types]
            lines.append(f"- Domain Types: {', '.join(dts)}")
        if self.subtasks:
            lines += ["", "## Decomposed Subtasks"]
            for st in self.subtasks:
                targets = ", ".join(st.target_types + st.target_functions) or "unspecified"
                lines.append(
                    f"- **{st.id}** (`{st.kind}`, targets={targets}): "
                    f"intra=`{st.intra_task_logic or 'n/a'}`; inter=`{st.inter_task_protocol or 'n/a'}`"
                )
        lines.append("")
        return "\n".join(lines)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "title": self.title,
            "summary": self.summary,
            "goals": [g.as_dict() for g in self.goals],
            "assumptions": [a.as_dict() for a in self.assumptions],
            "scope": self.scope.as_dict(),
            "entities": self.entities.as_dict(),
            "subtasks": [st.as_dict() for st in self.subtasks],
            "requirement_mappings": copy.deepcopy(self.requirement_mappings),
            "contract": copy.deepcopy(self.contract),
            "source_nl": self.source_nl,
        }

    @classmethod
    def from_raw(cls, raw: dict[str, Any], *, source_nl: str = "", default_title: str = "plan") -> "IntentContract":
        if not isinstance(raw, dict):
            raise ValueError("intent_contract output must be a JSON object")
        title = str(raw.get("title") or raw.get("name") or default_title).strip() or default_title
        summary = str(raw.get("summary") or "").strip()
        goals = [
            GoalItem.from_raw(item, fallback_index=i)
            for i, item in enumerate(raw.get("goals") or [], start=1)
        ]
        assumptions = [
            AssumptionItem.from_raw(item, fallback_index=i)
            for i, item in enumerate(raw.get("assumptions") or [], start=1)
        ]
        scope = ScopeSpec.from_raw(raw.get("scope") or {})
        entities = GroundedEntities.from_raw(raw.get("entities") or {})
        subtasks = [
            SubtaskSpec.from_raw(item, fallback_index=i)
            for i, item in enumerate(raw.get("subtasks") or [], start=1)
        ]
        if not subtasks:
            subtasks = _derive_default_subtasks(entities, goals)
        contract = raw.get("contract")
        if not isinstance(contract, dict):
            raise ValueError("intent_contract JSON missing object field 'contract'")
        contract_copy = copy.deepcopy(contract)
        contract_copy.setdefault("name", title.replace("_", "-"))
        raw_mappings = raw.get("requirement_mappings")
        requirement_mappings = (
            [dict(m) for m in raw_mappings if isinstance(m, dict)]
            if isinstance(raw_mappings, list)
            else []
        )
        return cls(
            title=title,
            summary=summary,
            goals=goals,
            assumptions=assumptions,
            scope=scope,
            entities=entities,
            contract=contract_copy,
            subtasks=subtasks,
            requirement_mappings=requirement_mappings,
            source_nl=source_nl or str(raw.get("source_nl") or ""),
        )


@dataclass
class ProofSummary:
    """Formal UniPN + ConcIR proof metrics backing the verified Plan."""

    status: str
    complete: bool
    states_explored: int | None = None
    transitions_explored: int | None = None
    por_enabled: bool | None = None
    por_pruned_edges: int | None = None
    por_disabled_reason: str | None = None
    truncated: bool = False
    truncation_reason: str | None = None
    frontier_state_count: int = 0
    properties: list[dict[str, Any]] = field(default_factory=list)
    lock_order_edges: list[dict[str, Any]] = field(default_factory=list)
    cross_module_lock_cycle: bool = False
    scir_rounds: int = 1
    repair_mode: str = "clean"

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "complete": self.complete,
            "states_explored": self.states_explored,
            "transitions_explored": self.transitions_explored,
            "por_enabled": self.por_enabled,
            "por_pruned_edges": self.por_pruned_edges,
            "por_disabled_reason": self.por_disabled_reason,
            "truncated": self.truncated,
            "truncation_reason": self.truncation_reason,
            "frontier_state_count": self.frontier_state_count,
            "properties": list(self.properties),
            "lock_order_edges": list(self.lock_order_edges),
            "cross_module_lock_cycle": self.cross_module_lock_cycle,
            "scir_rounds": self.scir_rounds,
            "repair_mode": self.repair_mode,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ProofSummary":
        return cls(
            status=str(data.get("status") or "UNKNOWN"),
            complete=bool(data.get("complete", False)),
            states_explored=data.get("states_explored"),
            transitions_explored=data.get("transitions_explored"),
            por_enabled=data.get("por_enabled"),
            por_pruned_edges=data.get("por_pruned_edges"),
            por_disabled_reason=data.get("por_disabled_reason"),
            truncated=bool(data.get("truncated", False)),
            truncation_reason=data.get("truncation_reason"),
            frontier_state_count=int(data.get("frontier_state_count") or 0),
            properties=list(data.get("properties") or []),
            lock_order_edges=list(data.get("lock_order_edges") or []),
            cross_module_lock_cycle=bool(data.get("cross_module_lock_cycle", False)),
            scir_rounds=int(data.get("scir_rounds") or 1),
            repair_mode=str(data.get("repair_mode") or "clean"),
        )


@dataclass
class PlanBundle:
    """Persisted Verified Plan produced by Stage 0-2 before Safe Rust codegen."""

    title: str
    nl_spec: str
    intent: IntentContract
    contract: dict[str, Any]
    scir: dict[str, Any]
    lowered_cir: dict[str, Any] | None
    trace_map: dict[str, Any] | None
    proof_summary: ProofSummary
    plan_md: str
    plan_hash: str
    approved: bool = False
    repaired_cir: dict[str, Any] | None = None
    needs_plan_reapproval: bool = False
    needs_reverification: bool = False
    requirement_diff: dict[str, Any] | None = None
    plan_schema_version: int = 2
    revision_history: list[str] = field(default_factory=list)
    approval_source: str | None = None
    approved_by: str | None = None
    task_identity_id: str | None = None
    previous_plan_hash: str | None = None
    authorized_intent: dict[str, Any] | None = None
    verification_config: dict[str, Any] = field(default_factory=dict)
    migration_source: dict[str, Any] | None = None
    contract_explanation: dict[str, Any] | None = None
    out_dir: str | None = None
    llm_trace_dir: str | None = None
    plan_md_path: str | None = None
    plan_bundle_path: str | None = None
    schema: str = "concplan-plan-bundle/2"

    def compute_hash(self) -> str:
        if int(self.plan_schema_version) <= 1 and self.repaired_cir is None:
            return compute_plan_hash(self.contract, self.scir)
        return compute_bundle_hash(
            plan_schema_version=int(self.plan_schema_version),
            nl_spec=self.nl_spec,
            plan_md=self.plan_md,
            intent=self.intent,
            contract=self.contract,
            scir=self.scir,
            lowered_cir=self.lowered_cir,
            repaired_cir=self.repaired_cir,
            trace_map=self.trace_map,
            verification_config=self.verification_config,
            proof_summary=self.proof_summary,
            authorized_intent=self.authorized_intent,
            task_identity_id=self.task_identity_id,
            previous_plan_hash=self.previous_plan_hash,
        )

    def effective_cir(self) -> dict[str, Any] | None:
        """Return the buildable CIR artifact (repaired CIR overrides lowered CIR, never raw SCIR)."""
        if self.repaired_cir is not None:
            return self.repaired_cir
        return self.lowered_cir

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "plan_schema_version": int(self.plan_schema_version),
            "title": self.title,
            "nl_spec": self.nl_spec,
            "approved": bool(self.approved),
            "needs_plan_reapproval": bool(self.needs_plan_reapproval),
            "needs_reverification": bool(self.needs_reverification),
            "plan_hash": self.plan_hash,
            "previous_plan_hash": self.previous_plan_hash,
            "approval_source": self.approval_source,
            "approved_by": self.approved_by,
            "task_identity_id": self.task_identity_id,
            "revision_history": list(self.revision_history),
            "requirement_diff": copy.deepcopy(self.requirement_diff),
            "authorized_intent": copy.deepcopy(self.authorized_intent),
            "verification_config": copy.deepcopy(self.verification_config),
            "migration_source": copy.deepcopy(self.migration_source),
            "intent": self.intent.as_dict(),
            "contract": copy.deepcopy(self.contract),
            "contract_explanation": self.contract_explanation,
            "scir": copy.deepcopy(self.scir),
            "lowered_cir": copy.deepcopy(self.lowered_cir) if self.lowered_cir is not None else None,
            "repaired_cir": copy.deepcopy(self.repaired_cir) if self.repaired_cir is not None else None,
            "trace_map": self.trace_map,
            "proof_summary": self.proof_summary.as_dict(),
            "out_dir": self.out_dir,
            "llm_trace_dir": self.llm_trace_dir,
            "plan_md_path": self.plan_md_path,
        }

    def save(self, out_dir: Path | str) -> Path:
        root = Path(out_dir).expanduser().resolve()
        root.mkdir(parents=True, exist_ok=True)
        self.out_dir = str(root)
        md_path = root / "plan.md"
        bundle_path = root / "plan_bundle.json"
        md_path.write_text(self.plan_md, encoding="utf-8")
        self.plan_md_path = str(md_path)
        self.plan_bundle_path = str(bundle_path)
        write_json(root / "intent_contract.json", self.intent.as_dict())
        write_json(root / "contract.json", self.contract)
        write_json(root / "design.scir.json", self.scir)
        if self.lowered_cir is not None:
            write_json(root / "lowered.cir.json", self.lowered_cir)
        if self.repaired_cir is not None:
            write_json(root / "repaired.cir.json", self.repaired_cir)
        if self.trace_map is not None:
            write_json(root / "trace_map.json", self.trace_map)
        write_json(root / "proof_summary.json", self.proof_summary.as_dict())
        return write_json(bundle_path, self.as_dict())

    @classmethod
    def load(cls, path_or_dir: Path | str) -> "PlanBundle":
        p = Path(path_or_dir).expanduser().resolve()
        bundle_file = (p / "plan_bundle.json") if p.is_dir() else p
        if not bundle_file.is_file():
            raise FileNotFoundError(f"plan_bundle.json not found at {bundle_file}")
        data = json.loads(bundle_file.read_text(encoding="utf-8"))
        md_file = Path(data.get("plan_md_path") or (bundle_file.parent / "plan.md"))
        plan_md = md_file.read_text(encoding="utf-8") if md_file.is_file() else ""
        intent = IntentContract.from_raw(
            data["intent"],
            source_nl=str(data.get("nl_spec") or ""),
            default_title=str(data.get("title") or "plan"),
        )
        raw_schema = str(data.get("schema") or "concplan-plan-bundle/1")
        default_version = 2 if raw_schema.endswith("/2") else 1
        schema_version = int(data.get("plan_schema_version") or default_version)
        raw_lowered = data.get("lowered_cir")
        lowered_cir = dict(raw_lowered) if isinstance(raw_lowered, dict) else None
        raw_repaired = data.get("repaired_cir")
        repaired_cir = dict(raw_repaired) if isinstance(raw_repaired, dict) else None
        return cls(
            title=str(data.get("title") or intent.title),
            nl_spec=str(data.get("nl_spec") or intent.source_nl),
            intent=intent,
            contract=dict(data["contract"]),
            scir=dict(data["scir"]),
            lowered_cir=lowered_cir,
            repaired_cir=repaired_cir,
            trace_map=data.get("trace_map"),
            proof_summary=ProofSummary.from_dict(data.get("proof_summary") or {}),
            plan_md=plan_md,
            # Never auto-fill a missing hash on load: invalid/missing hashes must fail admission.
            plan_hash=str(data.get("plan_hash") or ""),
            approved=bool(data.get("approved", False)),
            needs_plan_reapproval=bool(data.get("needs_plan_reapproval", False)),
            needs_reverification=bool(data.get("needs_reverification", False)),
            requirement_diff=(
                dict(data["requirement_diff"])
                if isinstance(data.get("requirement_diff"), dict)
                else None
            ),
            plan_schema_version=schema_version,
            revision_history=[str(x) for x in (data.get("revision_history") or [])],
            approval_source=(str(data["approval_source"]) if data.get("approval_source") is not None else None),
            approved_by=(str(data["approved_by"]) if data.get("approved_by") is not None else None),
            task_identity_id=(str(data["task_identity_id"]) if data.get("task_identity_id") is not None else None),
            previous_plan_hash=(str(data["previous_plan_hash"]) if data.get("previous_plan_hash") is not None else None),
            authorized_intent=(
                dict(data["authorized_intent"])
                if isinstance(data.get("authorized_intent"), dict)
                else None
            ),
            verification_config=(
                dict(data["verification_config"])
                if isinstance(data.get("verification_config"), dict)
                else {}
            ),
            migration_source=(
                dict(data["migration_source"])
                if isinstance(data.get("migration_source"), dict)
                else None
            ),
            contract_explanation=data.get("contract_explanation"),
            out_dir=str(bundle_file.parent),
            llm_trace_dir=data.get("llm_trace_dir"),
            plan_md_path=str(md_file) if md_file.is_file() else None,
            plan_bundle_path=str(bundle_file),
            schema=raw_schema,
        )


def migrate_legacy_plan_bundle(
    data_or_path: dict[str, Any] | Path | str,
    *,
    lowered_cir: dict[str, Any] | None = None,
    plan_md: str = "",
) -> PlanBundle:
    """Explicitly upgrade a legacy v1 PlanBundle payload into schema v2 requiring re-verification & re-approval.

    Legacy approvals, arbitrary unverified ``lowered_cir``, and unverified ``proof_summary``
    are stripped/invalidated so callers must re-run ``reverify_plan_bundle`` with the real backend.
    """
    del lowered_cir
    if isinstance(data_or_path, (Path, str)):
        loaded = PlanBundle.load(data_or_path)
        raw = loaded.as_dict()
        plan_md = plan_md or loaded.plan_md
    else:
        raw = dict(data_or_path)
    intent = IntentContract.from_raw(
        raw["intent"],
        source_nl=str(raw.get("nl_spec") or ""),
        default_title=str(raw.get("title") or "plan"),
    )
    nl_spec = str(raw.get("nl_spec") or intent.source_nl)
    task_id = str(raw.get("task_identity_id") or "") or _canonical_json_hash(
        {"nl_spec": nl_spec, "initial_goals": [g.as_dict() for g in intent.goals]}
    )[:16]
    legacy_proof = ProofSummary.from_dict(raw.get("proof_summary") or {})
    bundle = PlanBundle(
        title=str(raw.get("title") or intent.title),
        nl_spec=nl_spec,
        intent=intent,
        contract=dict(raw["contract"]),
        scir=dict(raw["scir"]),
        lowered_cir=None,
        repaired_cir=None,
        trace_map=None,
        proof_summary=ProofSummary(
            status="UNVERIFIED_MIGRATED",
            complete=False,
            repair_mode="migrated_v1_requires_reverification",
        ),
        plan_md=plan_md,
        plan_hash="",
        approved=False,
        needs_plan_reapproval=True,
        needs_reverification=True,
        requirement_diff=raw.get("requirement_diff") if isinstance(raw.get("requirement_diff"), dict) else None,
        plan_schema_version=2,
        revision_history=[str(x) for x in (raw.get("revision_history") or [])] + ["migrated_v1_to_v2"],
        approval_source=None,
        approved_by=None,
        task_identity_id=task_id,
        previous_plan_hash=str(raw.get("plan_hash") or "") or None,
        authorized_intent=intent.as_dict(),
        verification_config={"no_por": False, "migrated_from_v1": True},
        migration_source={
            "legacy_schema": raw.get("schema"),
            "legacy_plan_schema_version": raw.get("plan_schema_version"),
            "legacy_approved": bool(raw.get("approved", False)),
            "legacy_proof_status": legacy_proof.status,
            "had_legacy_lowered_cir": raw.get("lowered_cir") is not None,
        },
        contract_explanation=raw.get("contract_explanation"),
        out_dir=raw.get("out_dir"),
        llm_trace_dir=raw.get("llm_trace_dir"),
        plan_md_path=raw.get("plan_md_path"),
        schema="concplan-plan-bundle/2",
    )
    bundle.plan_hash = bundle.compute_hash()
    return bundle
