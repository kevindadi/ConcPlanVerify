"""Data models for v7 NL-only Verified Plan Mode."""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..core.json_utils import sha256_text, write_json
from ..formalize.models import DomainTypeEntity, GroundedEntities, ResourceEntity


def compute_plan_hash(contract: dict[str, Any], scir: dict[str, Any]) -> str:
    """Compute a deterministic canonical hash binding approved contract and verified SCIR."""
    canonical = json.dumps(
        {"contract": contract, "scir": scir},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return sha256_text(canonical)


@dataclass
class GoalItem:
    """One extracted concurrency or sequential-scope goal (`G1..Gn`)."""

    id: str
    category: str = "safety"  # safety | liveness | reachability | sequential_scope
    verifiable: bool = True
    description: str = ""

    def __post_init__(self) -> None:
        self.id = str(self.id).strip() or "G1"
        self.category = str(self.category or "safety").strip().lower()
        if self.category in {"sequential_scope", "sequential_hole"}:
            self.verifiable = False
        self.description = str(self.description).strip()

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "verifiable": bool(self.verifiable),
            "description": self.description,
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
        return cls(id=gid, category=cat, verifiable=verifiable, description=desc)


@dataclass
class AssumptionItem:
    """One explicit engineering default assumption (`A1..Ak`)."""

    id: str
    dimension: str
    assumption: str
    rationale: str = ""
    override_hint: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "dimension": self.dimension,
            "assumption": self.assumption,
            "rationale": self.rationale,
            "override_hint": self.override_hint,
        }

    @classmethod
    def from_raw(cls, raw: Any, *, fallback_index: int = 1) -> "AssumptionItem":
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, str):
            return cls(id=f"A{fallback_index}", dimension="general", assumption=raw.strip())
        if not isinstance(raw, dict):
            raise ValueError(f"invalid assumption entry: {raw!r}")
        return cls(
            id=str(raw.get("id") or f"A{fallback_index}").strip(),
            dimension=str(raw.get("dimension") or "general").strip(),
            assumption=str(raw.get("assumption") or raw.get("default") or "").strip(),
            rationale=str(raw.get("rationale") or raw.get("reason") or "").strip(),
            override_hint=str(raw.get("override_hint") or "").strip(),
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
        return cls(
            title=title,
            summary=summary,
            goals=goals,
            assumptions=assumptions,
            scope=scope,
            entities=entities,
            contract=contract_copy,
            subtasks=subtasks,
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
    lowered_cir: dict[str, Any]
    trace_map: dict[str, Any] | None
    proof_summary: ProofSummary
    plan_md: str
    plan_hash: str
    approved: bool = False
    revision_history: list[str] = field(default_factory=list)
    contract_explanation: dict[str, Any] | None = None
    out_dir: str | None = None
    llm_trace_dir: str | None = None
    plan_md_path: str | None = None
    plan_bundle_path: str | None = None
    schema: str = "concplan-plan-bundle/1"

    def compute_hash(self) -> str:
        return compute_plan_hash(self.contract, self.scir)

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "title": self.title,
            "nl_spec": self.nl_spec,
            "approved": bool(self.approved),
            "plan_hash": self.plan_hash,
            "revision_history": list(self.revision_history),
            "intent": self.intent.as_dict(),
            "contract": copy.deepcopy(self.contract),
            "contract_explanation": self.contract_explanation,
            "scir": copy.deepcopy(self.scir),
            "lowered_cir": copy.deepcopy(self.lowered_cir),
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
        write_json(root / "lowered.cir.json", self.lowered_cir)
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
        return cls(
            title=str(data.get("title") or intent.title),
            nl_spec=str(data.get("nl_spec") or intent.source_nl),
            intent=intent,
            contract=dict(data["contract"]),
            scir=dict(data["scir"]),
            lowered_cir=dict(data.get("lowered_cir") or data["scir"]),
            trace_map=data.get("trace_map"),
            proof_summary=ProofSummary.from_dict(data.get("proof_summary") or {}),
            plan_md=plan_md,
            plan_hash=str(data.get("plan_hash") or compute_plan_hash(data["contract"], data["scir"])),
            approved=bool(data.get("approved", False)),
            revision_history=[str(x) for x in (data.get("revision_history") or [])],
            contract_explanation=data.get("contract_explanation"),
            out_dir=str(bundle_file.parent),
            llm_trace_dir=data.get("llm_trace_dir"),
            plan_md_path=str(md_file) if md_file.is_file() else None,
            plan_bundle_path=str(bundle_file),
        )
