"""Data models for contract validation entities and deterministic explanations."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class DomainTypeEntity:
    """Grounded domain payload type discovered in requirements (often lowered to a TypeHole)."""

    name: str
    description: str = ""
    kind: str = "hole"  # "hole" | "struct" | "array" | "primitive"
    fields: list[dict[str, Any]] = field(default_factory=list)
    req: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "kind": self.kind,
        }
        if self.fields:
            out["fields"] = list(self.fields)
        if self.req:
            out["req"] = list(self.req)
        return out

    @classmethod
    def from_raw(cls, raw: Any) -> "DomainTypeEntity":
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, str):
            return cls(name=raw.strip())
        if isinstance(raw, dict):
            return cls(
                name=str(raw.get("name") or raw.get("type_name") or "").strip(),
                description=str(raw.get("description") or raw.get("desc") or "").strip(),
                kind=str(raw.get("kind") or "hole").strip().lower(),
                fields=list(raw.get("fields") or []),
                req=[str(r) for r in (raw.get("req") or [])],
            )
        raise ValueError(f"invalid domain_type entry: {raw!r}")


@dataclass
class ResourceEntity:
    """Typed concurrency resource metadata produced during symbol anchoring."""

    name: str
    kind: str = ""  # Mutex | RwLock | Condvar | Channel | Semaphore | Atomic | Var
    domain: str = ""
    init: Any = None
    description: str = ""

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name}
        if self.kind:
            out["kind"] = self.kind
        if self.domain:
            out["domain"] = self.domain
        if self.init is not None:
            out["init"] = self.init
        if self.description:
            out["description"] = self.description
        return out

    @classmethod
    def from_raw(cls, raw: Any) -> "ResourceEntity":
        if isinstance(raw, cls):
            return raw
        if isinstance(raw, str):
            return cls(name=raw.strip())
        if isinstance(raw, dict):
            return cls(
                name=str(raw.get("name") or "").strip(),
                kind=str(raw.get("kind") or raw.get("type") or "").strip(),
                domain=str(raw.get("domain") or raw.get("base") or "").strip(),
                init=raw.get("init"),
                description=str(raw.get("description") or raw.get("desc") or "").strip(),
            )
        raise ValueError(f"invalid resource entry: {raw!r}")


@dataclass
class GroundedEntities:
    """Entities extracted from natural language to ground contract predicates and SCIR design."""

    roles: list[str] = field(default_factory=list)
    resources: list[str] = field(default_factory=list)
    domain_types: list[DomainTypeEntity] = field(default_factory=list)
    resource_specs: list[ResourceEntity] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "roles": list(self.roles),
            "resources": list(self.resources),
            "domain_types": [dt.as_dict() for dt in self.domain_types],
        }
        if self.resource_specs:
            out["resource_specs"] = [rs.as_dict() for rs in self.resource_specs]
        return out

    @classmethod
    def from_raw(cls, raw: Any) -> "GroundedEntities":
        if isinstance(raw, cls):
            return raw
        if not isinstance(raw, dict):
            return cls()
        roles = [str(r).strip() for r in (raw.get("roles") or raw.get("functions") or []) if str(r).strip()]
        resources: list[str] = []
        spec_by_name: dict[str, ResourceEntity] = {}
        for item in raw.get("resources") or []:
            if isinstance(item, dict) or isinstance(item, ResourceEntity):
                rs = ResourceEntity.from_raw(item)
                if rs.name:
                    resources.append(rs.name)
                    if rs.name not in spec_by_name and (rs.kind or rs.domain or rs.init is not None or rs.description):
                        spec_by_name[rs.name] = rs
            else:
                name = str(item).strip()
                if name:
                    resources.append(name)
        for item in raw.get("resource_specs") or []:
            rs = ResourceEntity.from_raw(item)
            if rs.name:
                if rs.name not in resources:
                    resources.append(rs.name)
                if rs.name not in spec_by_name:
                    spec_by_name[rs.name] = rs
        raw_dts = raw.get("domain_types") or raw.get("types") or []
        domain_types = [
            dt for dt in (DomainTypeEntity.from_raw(item) for item in raw_dts) if dt.name
        ]
        return cls(
            roles=list(dict.fromkeys(roles)),
            resources=list(dict.fromkeys(resources)),
            domain_types=domain_types,
            resource_specs=list(spec_by_name.values()),
        )


@dataclass
class SanityIssue:
    """One finding emitted by Rust SSoT contract sanity checking."""

    severity: str  # "error" | "warning"
    code: str
    message: str
    property_id: str | None = None
    clause_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "severity": self.severity,
            "code": self.code,
            "message": self.message,
            "property_id": self.property_id,
            "clause_id": self.clause_id,
        }


@dataclass
class SanityCheckReport:
    """Aggregate result of Rust SSoT contract sanity checks."""

    ok: bool
    issues: list[SanityIssue] = field(default_factory=list)
    checked_properties: int = 0
    checked_preserved: int = 0
    checked_domain_invariants: int = 0

    @property
    def errors(self) -> list[SanityIssue]:
        return [i for i in self.issues if i.severity == "error"]

    @property
    def warnings(self) -> list[SanityIssue]:
        return [i for i in self.issues if i.severity != "error"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "checked_properties": self.checked_properties,
            "checked_preserved": self.checked_preserved,
            "checked_domain_invariants": self.checked_domain_invariants,
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "issues": [i.as_dict() for i in self.issues],
        }


@dataclass
class ContractExplanation:
    """Deterministic natural-language back-translation of a verification contract."""

    name: str
    properties: list[dict[str, Any]] = field(default_factory=list)
    preserved: list[dict[str, Any]] = field(default_factory=list)
    domain_invariants: list[dict[str, Any]] = field(default_factory=list)
    schema: str = "concir-contract-explanation/1"
    source: str = "concir-backend"

    def as_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "name": self.name,
            "source": self.source,
            "properties": list(self.properties),
            "preserved": list(self.preserved),
            "domain_invariants": list(self.domain_invariants),
        }

    def render_markdown(self) -> str:
        lines = [f"# Contract Explanation: {self.name}", ""]
        lines.append("## Properties")
        if not self.properties:
            lines.append("- _none_")
        for p in self.properties:
            req_tag = f" [req: {', '.join(p.get('req') or [])}]" if p.get("req") else ""
            nv_tag = " (non-vacuous)" if p.get("non_vacuous") else ""
            lines.append(
                f"- **`{p.get('id')}`** (`{p.get('kind')}`{nv_tag}){req_tag}: {p.get('explanation')}"
            )
        if self.domain_invariants:
            lines.append("")
            lines.append("## Domain Invariants")
            for d in self.domain_invariants:
                lines.append(
                    f"- **`{d.get('id')}`** (`{d.get('kind')}`): {d.get('explanation')}"
                )
        lines.append("")
        lines.append("## Preserved Behaviors")
        if not self.preserved:
            lines.append("- _none_")
        for pr in self.preserved:
            req_tag = f" [req: {', '.join(pr.get('req') or [])}]" if pr.get("req") else ""
            lines.append(f"- **{pr.get('description', 'preserved')}**{req_tag}: {pr.get('explanation')}")
        lines.append("")
        return "\n".join(lines)
